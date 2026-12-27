import datetime
from typing import Any, Dict, Optional

from pydantic import ValidationError

from config.db import mongo_db
from schemas.errors import validation_error_message
from schemas.reports import FeatureRequestCreate
from services.account_service import owner_account_id


class FeatureRequestFunctions:
    @staticmethod
    def insert_feature_request(
        guild_id: Optional[int],
        user_id: int,
        channel_id: int,
        request: str,
        link: Optional[str] = None,
        attachment_url: Optional[str] = None,
    ) -> Dict[str, Any]:
        try:
            report = FeatureRequestCreate(
                guild_id=guild_id,
                user_id=user_id,
                account_id=owner_account_id(mongo_db, user_id),
                channel_id=channel_id,
                request=request,
                link=link,
                attachment_url=attachment_url,
                created_at=datetime.datetime.utcnow().isoformat(),
            )
        except ValidationError as exc:
            raise ValueError(validation_error_message(exc)) from None

        document = report.model_dump()

        result = mongo_db["feature_requests"].insert_one(document)
        document["_id"] = result.inserted_id
        return document

