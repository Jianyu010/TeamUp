"""What the Server adds when it hands messages to a reader (docs/modules/same-account-orders.md)."""


def answered_no(*messages):
    """History rows for these messages: exactly their fields, and ``same_account``, which is false.

    The answer to sending has no such field, because it has no reader.
    """
    assert not any("same_account" in message for message in messages)
    return [{**message, "same_account": False} for message in messages]
