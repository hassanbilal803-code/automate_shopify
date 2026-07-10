from app.webhooks.whatsapp_mapping import parse_inbound_messages


def _wrap(messages: list) -> dict:
    return {"entry": [{"changes": [{"value": {"messages": messages}}]}]}


class TestParseInboundMessages:
    def test_text_message_parsed(self):
        payload = _wrap(
            [{"from": "923001234567", "id": "wamid.abc123", "type": "text", "text": {"body": "confirm"}}]
        )
        result = parse_inbound_messages(payload)
        assert len(result) == 1
        assert result[0].phone == "923001234567"
        assert result[0].text == "confirm"
        assert result[0].button_id is None
        assert result[0].message_id == "wamid.abc123"

    def test_button_reply_parsed(self):
        payload = _wrap(
            [
                {
                    "from": "923001234567",
                    "id": "wamid.def456",
                    "type": "interactive",
                    "interactive": {"type": "button_reply", "button_reply": {"id": "confirm_order", "title": "Confirm"}},
                }
            ]
        )
        result = parse_inbound_messages(payload)
        assert len(result) == 1
        assert result[0].button_id == "confirm_order"
        assert result[0].text is None
        assert result[0].message_id == "wamid.def456"

    def test_message_without_id_parses_with_none_message_id(self):
        payload = _wrap([{"from": "923001234567", "type": "text", "text": {"body": "confirm"}}])
        result = parse_inbound_messages(payload)
        assert len(result) == 1
        assert result[0].message_id is None

    def test_status_update_payload_yields_no_messages(self):
        payload = {"entry": [{"changes": [{"value": {"statuses": [{"status": "delivered"}]}}]}]}
        assert parse_inbound_messages(payload) == []

    def test_empty_entry_yields_no_messages(self):
        assert parse_inbound_messages({"entry": []}) == []

    def test_missing_entry_key_yields_no_messages(self):
        assert parse_inbound_messages({}) == []

    def test_message_without_from_is_skipped(self):
        payload = _wrap([{"type": "text", "text": {"body": "hi"}}])
        assert parse_inbound_messages(payload) == []

    def test_unsupported_message_type_is_skipped(self):
        payload = _wrap([{"from": "923001234567", "type": "image", "image": {"id": "abc"}}])
        assert parse_inbound_messages(payload) == []

    def test_multiple_messages_across_entries(self):
        payload = {
            "entry": [
                {"changes": [{"value": {"messages": [{"from": "1", "type": "text", "text": {"body": "a"}}]}}]},
                {"changes": [{"value": {"messages": [{"from": "2", "type": "text", "text": {"body": "b"}}]}}]},
            ]
        }
        result = parse_inbound_messages(payload)
        assert [m.phone for m in result] == ["1", "2"]

    def test_non_button_reply_interactive_type_is_skipped(self):
        payload = _wrap(
            [{"from": "923001234567", "type": "interactive", "interactive": {"type": "list_reply", "list_reply": {"id": "x"}}}]
        )
        assert parse_inbound_messages(payload) == []
