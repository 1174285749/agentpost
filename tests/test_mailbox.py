import json

import pytest

from agentpost.mailbox import Mailbox, MailboxError, load_letter, replace_metadata_value, split_frontmatter


def test_init_creates_layout_and_config(tmp_path):
    root = tmp_path / "bus"
    mailbox = Mailbox(root)
    mailbox.init(["alpha", "beta"])

    assert (root / "mailbox" / "to-alpha").is_dir()
    assert (root / "mailbox" / "to-beta").is_dir()
    assert (root / "mailbox" / "archive").is_dir()
    config = json.loads((root / "agentbus.json").read_text())
    assert config["version"] == 1
    assert sorted(config["roles"]) == ["alpha", "beta"]


def test_send_writes_frontmatter_and_open_status(tmp_path):
    mailbox = Mailbox(tmp_path)
    mailbox.init(["alpha"])
    letter = mailbox.send(
        to="alpha",
        sender="beta",
        message_type="note",
        subject="Hello: world",
        body="first line\nsecond line\n",
    )

    text = letter.path.read_text()
    assert text.startswith("---\nid: 0001\n")
    assert "to: alpha\n" in text
    assert "from: beta\n" in text
    assert "type: note\n" in text
    assert "status: open\n" in text
    assert 'subject: "Hello: world"\n' in text
    metadata, body = split_frontmatter(text)
    assert metadata["status"] == "open"
    assert metadata["subject"] == "Hello: world"
    assert body == "first line\nsecond line\n"


def test_unsafe_frontmatter_values_are_yaml_compatible_quoted_strings(tmp_path):
    mailbox = Mailbox(tmp_path)
    mailbox.init(["alpha"])
    letter = mailbox.send("alpha", "tester", "note", 'say: "hi" # now', "body")
    text = letter.path.read_text()
    assert r'subject: "say: \"hi\" # now"' in text
    assert load_letter(letter.path).subject == 'say: "hi" # now'


def test_ids_are_global_across_boxes_and_archive(tmp_path):
    mailbox = Mailbox(tmp_path)
    mailbox.init(["alpha", "beta"])
    first = mailbox.send("alpha", "tester", "note", "one", "")
    second = mailbox.send("beta", "tester", "note", "two", "")
    mailbox.archive(first.message_id)
    third = mailbox.send("alpha", "tester", "note", "three", "")

    assert first.message_id == "0001"
    assert second.message_id == "0002"
    assert third.message_id == "0003"
    assert not first.path.exists()
    assert (mailbox.archive_dir / first.path.name).exists()


def test_archive_marks_done_moves_file_and_preserves_body(tmp_path):
    mailbox = Mailbox(tmp_path)
    mailbox.init(["alpha"])
    letter = mailbox.send("alpha", "tester", "note", "archive me", "body line\n")

    archived = mailbox.archive("1")

    assert archived.status == "done"
    assert archived.path.parent == mailbox.archive_dir
    assert not letter.path.exists()
    assert archived.body == "body line\n"
    again = mailbox.archive("0001")
    assert again.path == archived.path
    assert again.status == "done"


def test_legacy_unfenced_letter_is_readable_and_archived(tmp_path):
    mailbox = Mailbox(tmp_path)
    mailbox.init(["alpha"])
    path = mailbox.box_dir("alpha") / "0009-legacy.md"
    path.write_text(
        "id: 0009\nfrom: legacy\ntype: note\nstatus: open\ndate: 2026-01-01\n\nlegacy body\n",
        encoding="utf-8",
    )

    letter = load_letter(path)
    assert letter.status == "open"
    assert letter.body == "legacy body\n"

    archived = mailbox.archive("0009")
    assert archived.status == "done"
    assert archived.body == "legacy body\n"
    text = archived.path.read_text()
    assert text.startswith("id: 0009\n")


def test_metadata_insert_handles_missing_trailing_newline():
    updated = replace_metadata_value("id: 0001", "status", "done")
    assert updated == "id: 0001\nstatus: done\n"


def test_send_to_unknown_role_is_rejected(tmp_path):
    mailbox = Mailbox(tmp_path)
    mailbox.init(["alpha"])
    with pytest.raises(MailboxError, match="unknown role"):
        mailbox.send("beta", "sender", "note", "subject", "")


def test_invalid_role_is_rejected(tmp_path):
    mailbox = Mailbox(tmp_path)
    with pytest.raises(MailboxError):
        mailbox.send("../bad", "sender", "note", "subject", "")
