"""Behavioral tests for Telegram backup, log export, cleanup, and JSON upload handlers."""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from src import runtime as rt  # noqa: E402
from src.tg import files as tg_files  # noqa: E402


def _make_bot(sent: list, edited: list, docs: list, answered: list):
    return SimpleNamespace(
        clear_step_handler_by_chat_id=lambda _cid: None,
        send_message=lambda cid, text, **kw: sent.append((cid, text, kw)),
        send_document=lambda cid, doc, **kw: docs.append((cid, doc, kw)),
        edit_message_text=lambda text, cid, mid, **kw: edited.append((cid, mid, text, kw)),
        answer_callback_query=lambda call_id, text=None, **kw: answered.append((call_id, text, kw)),
        get_file=lambda fid: SimpleNamespace(file_path=f"files/{fid}.json"),
        download_file=lambda _fp: b'{"autosmm_backup_version": 2}',
    )


def _call(data: str, chat_id: int = 10, message_id: int = 20, user_id: int = 42):
    return SimpleNamespace(
        id="cb1",
        data=data,
        message=SimpleNamespace(chat=SimpleNamespace(id=chat_id), message_id=message_id),
        from_user=SimpleNamespace(id=user_id),
    )


class TestTgFilesHandlers:
    def test_full_backup_confirm_success_missing_and_send_error(self, tmp_path, monkeypatch):
        sent, edited, docs, answered = [], [], [], []
        monkeypatch.setattr(rt.STATE, "bot", _make_bot(sent, edited, docs, answered))
        backup_file = tmp_path / "backup.json"
        backup_file.write_text('{"ok": true}', encoding="utf-8")

        with (
            mock.patch.object(tg_files, "create_full_backup", return_value=str(backup_file)),
            mock.patch.object(tg_files, "files_menu") as menu_mock,
        ):
            tg_files.full_backup_confirm(_call("asmm:full_backup_confirm"))
        assert len(docs) == 1
        menu_mock.assert_called_once()

        with (
            mock.patch.object(tg_files, "create_full_backup", side_effect=RuntimeError("disk full")),
            mock.patch.object(tg_files, "files_menu"),
        ):
            tg_files.full_backup_confirm(_call("asmm:full_backup_confirm"))
        assert any("Не удалось создать бэкап" in txt for _, txt, _ in sent)

        with (
            mock.patch.object(tg_files, "create_full_backup", return_value=str(backup_file)),
            mock.patch.object(rt.STATE.bot, "send_document", side_effect=RuntimeError("network")),
            mock.patch.object(tg_files, "files_menu"),
        ):
            tg_files.full_backup_confirm(_call("asmm:full_backup_confirm"))
        assert any("Не удалось отправить бэкап" in txt for _, txt, _ in sent)

    def test_restore_cleanup_and_delete_prompts(self, monkeypatch):
        sent, edited, docs, answered = [], [], [], []
        monkeypatch.setattr(rt.STATE, "bot", _make_bot(sent, edited, docs, answered))

        with mock.patch.object(tg_files, "set_tg_state") as set_state_mock:
            tg_files.restore_backup_prompt(_call("asmm:restore_backup_prompt"))
        set_state_mock.assert_called_once()
        assert "Загрузка бэкапа" in edited[-1][2]

        tg_files.autosmm_cleanup_menu(_call("asmm:cleanup_menu"))
        assert "Очистка AutoSMM" in edited[-1][2]
        tg_files.full_autosmm_delete_prompt(_call("asmm:full_delete_prompt"))
        assert "Очистить данные AutoSMM?" in edited[-1][2]

        with mock.patch.object(tg_files, "_delete_autosmm_data_for_chat") as del_mock:
            tg_files.full_autosmm_delete_confirm(_call("asmm:full_delete_confirm"))
        del_mock.assert_called_once_with(10)

    def test_send_log_file_async_handles_empty_populated_and_error(self, tmp_path, monkeypatch):
        sent, edited, docs, answered = [], [], [], []
        monkeypatch.setattr(rt.STATE, "bot", _make_bot(sent, edited, docs, answered))
        missing_log = tmp_path / "missing.log"
        monkeypatch.setattr(rt.PATHS, "log_path", str(missing_log))

        done = threading.Event()
        orig_send = rt.STATE.bot.send_message
        monkeypatch.setattr(rt.STATE.bot, "send_message", lambda cid, txt, **kw: (orig_send(cid, txt, **kw), done.set()))
        tg_files.send_log_file_async(10, "Logs", on_empty_text="Empty")
        assert done.wait(timeout=2.0)
        assert sent[-1][1] == "Empty"

        # Populated log
        real_log = tmp_path / "autosmm.log"
        real_log.write_text("line1\nline2\n", encoding="utf-8")
        monkeypatch.setattr(rt.PATHS, "log_path", str(real_log))
        done_doc = threading.Event()
        orig_doc = rt.STATE.bot.send_document
        monkeypatch.setattr(rt.STATE.bot, "send_document", lambda cid, doc, **kw: (orig_doc(cid, doc, **kw), done_doc.set()))
        with mock.patch.object(tg_files, "read_log_export_bytes", return_value=("autosmm.log", b"line1\n", 1)):
            tg_files.send_log_file_async(10, "Logs")
            assert done_doc.wait(timeout=2.0)
        assert len(docs) == 1

        # Read error
        done_err = threading.Event()
        monkeypatch.setattr(rt.STATE.bot, "send_message", lambda cid, txt, **kw: (orig_send(cid, txt, **kw), done_err.set()))
        with mock.patch.object(tg_files, "read_log_export_bytes", side_effect=OSError("perm")):
            tg_files.send_log_file_async(10, "Logs")
            assert done_err.wait(timeout=2.0)
        assert "Ошибка отправки лог-файла" in sent[-1][1]

        with (
            mock.patch.object(tg_files, "send_log_file_async") as log_mock,
            mock.patch.object(tg_files, "_render_files_menu"),
        ):
            tg_files.export_errors(_call("asmm:export_errors"))
        log_mock.assert_called_once()

    def test_receive_and_restore_json_document_validation_paths(self, monkeypatch):
        sent, edited, docs, answered = [], [], [], []
        monkeypatch.setattr(rt.STATE, "bot", _make_bot(sent, edited, docs, answered))

        def _msg(doc=None, user_id: int = 42):
            return SimpleNamespace(chat=SimpleNamespace(id=10), from_user=SimpleNamespace(id=user_id), document=doc)

        with mock.patch.object(tg_files, "is_authorized_tg_user", return_value=False):
            tg_files.handle_backup_restore_upload(_msg(SimpleNamespace(file_id="f1", file_size=10), user_id=99))
        assert sent == []

        with mock.patch.object(tg_files, "is_authorized_tg_user", return_value=True):
            tg_files.handle_backup_restore_upload(_msg(None))
            assert "JSON-файл документом" in sent[-1][1]

            tg_files.handle_backup_restore_upload(_msg(SimpleNamespace(file_id="big", file_size=tg_files.MAX_BACKUP_UPLOAD_BYTES + 1)))
            assert "слишком большой" in sent[-1][1]

            with mock.patch.object(rt.STATE.bot, "download_file", return_value=b"x" * (tg_files.MAX_BACKUP_UPLOAD_BYTES + 1)):
                tg_files.handle_backup_restore_upload(_msg(SimpleNamespace(file_id="big2", file_size=10)))
            assert "превышает лимит" in sent[-1][1]

            with mock.patch.object(rt.STATE.bot, "download_file", return_value=b"{broken"):
                tg_files.handle_backup_restore_upload(_msg(SimpleNamespace(file_id="bad", file_size=10)))
            assert "Проверьте JSON" in sent[-1][1]

            with mock.patch.object(rt.STATE.bot, "download_file", side_effect=RuntimeError("https://api.telegram.org/file/botSECRET123/x")):
                tg_files.handle_backup_restore_upload(_msg(SimpleNamespace(file_id="err", file_size=10)))
            assert "ошибка при загрузке" in sent[-1][1]
            assert "SECRET123" not in sent[-1][1]

            payload = json.dumps({"autosmm_backup_version": 2}).encode("utf-8")
            with (
                mock.patch.object(rt.STATE.bot, "download_file", return_value=payload),
                mock.patch.object(tg_files, "restore_backup_wrapper", return_value=(True, "Restored OK")),
            ):
                tg_files.handle_backup_restore_upload(_msg(SimpleNamespace(file_id="ok", file_size=len(payload))))
            assert sent[-1][1] == "Restored OK"

            with (
                mock.patch.object(rt.STATE.bot, "download_file", return_value=payload),
                mock.patch.object(tg_files, "restore_backup_wrapper", return_value=(True, "R" * 5000)),
            ):
                tg_files.handle_backup_restore_upload(_msg(SimpleNamespace(file_id="ok", file_size=len(payload))))
            assert len(sent[-1][1]) <= 4096

            with (
                mock.patch.object(rt.STATE.bot, "download_file", return_value=payload),
                mock.patch.object(tg_files, "restore_backup_wrapper", side_effect=RuntimeError("SECRET456")),
            ):
                tg_files.handle_backup_restore_upload(_msg(SimpleNamespace(file_id="boom", file_size=len(payload))))
            assert "ошибка при восстановлении" in sent[-1][1]
            assert "SECRET456" not in sent[-1][1]

    def test_restore_prompt_rejects_missing_user_and_keeps_state_on_upload_error(self, monkeypatch):
        sent, edited, docs, answered = [], [], [], []
        monkeypatch.setattr(rt.STATE, "bot", _make_bot(sent, edited, docs, answered))

        with mock.patch.object(tg_files, "set_tg_state") as set_state_mock:
            tg_files.restore_backup_prompt(
                SimpleNamespace(
                    id="cb_nouser",
                    data="asmm:restore_backup_prompt",
                    message=SimpleNamespace(chat=SimpleNamespace(id=10), message_id=20),
                    from_user=None,
                )
            )
        set_state_mock.assert_not_called()
        assert "Не удалось определить пользователя" in edited[-1][2]

        msg = SimpleNamespace(
            chat=SimpleNamespace(id=10),
            from_user=SimpleNamespace(id=42),
            document=SimpleNamespace(file_id="bad", file_size=10),
        )
        with (
            mock.patch.object(tg_files, "is_authorized_tg_user", return_value=True),
            mock.patch.object(tg_files, "clear_tg_state") as clear_mock,
            mock.patch.object(rt.STATE.bot, "download_file", return_value=b"{broken"),
        ):
            ok, _ = tg_files._receive_tg_json_document(msg, context_label="файла бэкапа")
        assert ok is False
        clear_mock.assert_not_called()

        with (
            mock.patch.object(tg_files, "is_authorized_tg_user", return_value=True),
            mock.patch.object(tg_files, "clear_tg_state") as clear_mock,
            mock.patch.object(rt.STATE.bot, "download_file", return_value=b'{"autosmm_backup_version": 2}'),
        ):
            ok, data = tg_files._receive_tg_json_document(msg, context_label="файла бэкапа")
        assert ok is True
        assert data == {"autosmm_backup_version": 2}
        clear_mock.assert_called_once_with(10, 42)
