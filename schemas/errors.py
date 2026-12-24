from pydantic import ValidationError


def validation_error_message(exc: ValidationError) -> str:
    """Return the first validation message without Pydantic's technical wrapper."""
    return exc.errors()[0]["msg"].removeprefix("Value error, ")
