from pymongo import MongoClient

from config.env import settings
from config.mongo_env import DEFAULT_MONGO_DB

mongo_client = MongoClient(settings.mongo_uri)
mongo_db = mongo_client.get_default_database(DEFAULT_MONGO_DB)
