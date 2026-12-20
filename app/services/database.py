"""
Database Service
Handles MongoDB operations for storing messages and user data
"""

from datetime import timedelta
from motor.motor_asyncio import AsyncIOMotorClient
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError
from typing import Any, Dict, Optional, List

from app.config import settings
from app.models.schemas import (
    CLAIM_DONE,
    CLAIM_FAILED,
    CLAIM_PROCESSING,
    COL_CAMPAIGN_RECIPIENTS,
    COL_CAMPAIGNS,
    COL_CONTACTS,
    COL_MESSAGES,
    COL_SUPPRESSIONS,
    COL_TEMPLATES,
    COL_WEBHOOK_EVENTS,
    DIRECTION_INBOUND,
)
from app.models.states import MSG_FAILED, next_message_status
from app.utils.clock import utcnow
from app.utils.logger import logger
from app.utils.privacy import mask_phone

_PARTIAL_STRING = lambda field: {field: {"$type": "string"}}  # noqa: E731


class Database:
    """MongoDB database service"""
    
    _client: Optional[AsyncIOMotorClient] = None
    _db = None
    
    def __init__(self):
        """Initialize database connection"""
        if Database._client is None:
            Database._client = AsyncIOMotorClient(settings.MONGODB_URL)
            Database._db = Database._client[settings.MONGODB_DB_NAME]
            logger.info(f"Database client initialized: {settings.MONGODB_DB_NAME}")

    @classmethod
    def collection(cls, name: str):
        """Return a collection of the current database."""
        if cls._db is None:
            cls()
        return cls._db[name]

    @staticmethod
    async def _drop_legacy_message_id_index(messages) -> None:
        """
        Databases created before outbound messaging hold a plain unique index
        ``message_id_1``. MongoDB refuses to create the same index with a
        partial filter (IndexOptionsConflict), so drop the old one first.
        """
        existing = await messages.index_information()
        legacy = existing.get("message_id_1")
        if legacy is not None and "partialFilterExpression" not in legacy:
            await messages.drop_index("message_id_1")
            logger.info("Replaced the legacy message_id index")

    async def ensure_indexes(self) -> None:
        """
        Create every index the data model relies on. Safe to call repeatedly.

        Unique indexes on optional fields are partial ("field is a string") so
        documents that lack the field do not collide.
        """
        messages = self.collection(COL_MESSAGES)
        await self._drop_legacy_message_id_index(messages)
        await messages.create_index(
            "message_id", unique=True,
            partialFilterExpression=_PARTIAL_STRING("message_id"),
        )
        await messages.create_index(
            "client_ref", unique=True,
            partialFilterExpression=_PARTIAL_STRING("client_ref"),
        )
        await messages.create_index(
            "wamid", unique=True,
            partialFilterExpression=_PARTIAL_STRING("wamid"),
        )
        await messages.create_index([("campaign_id", 1), ("status", 1)])
        await messages.create_index("expires_at", expireAfterSeconds=0)

        contacts = self.collection(COL_CONTACTS)
        await contacts.create_index(
            "phone_e164", unique=True,
            partialFilterExpression=_PARTIAL_STRING("phone_e164"),
        )
        await contacts.create_index(
            "bsuid", unique=True,
            partialFilterExpression=_PARTIAL_STRING("bsuid"),
        )

        await self.collection(COL_SUPPRESSIONS).create_index("contact_id")
        await self.collection(COL_TEMPLATES).create_index(
            [("name", 1), ("language", 1)], unique=True
        )
        await self.collection(COL_CAMPAIGNS).create_index(
            [("status", 1), ("schedule_at", 1)]
        )

        recipients = self.collection(COL_CAMPAIGN_RECIPIENTS)
        await recipients.create_index(
            [("campaign_id", 1), ("contact_id", 1)], unique=True
        )
        await recipients.create_index([("state", 1), ("next_attempt_at", 1)])
        await recipients.create_index(
            "wamid", partialFilterExpression=_PARTIAL_STRING("wamid")
        )

        events = self.collection(COL_WEBHOOK_EVENTS)
        await events.create_index("event_id", unique=True)
        await events.create_index([("state", 1), ("lease_until", 1)])
        await events.create_index("expires_at", expireAfterSeconds=0)
    
    async def connect(self):
        """Establish database connection"""
        try:
            # Verify connection
            await Database._client.admin.command('ping')
            await self.ensure_indexes()
            logger.info("Database connection established")
        except Exception as e:
            logger.error(f"Database connection failed: {e}")
            raise
    
    async def close(self):
        """Close database connection"""
        if Database._client:
            Database._client.close()
            logger.info("Database connection closed")
    
    async def ping(self) -> bool:
        """Check database connection"""
        try:
            await Database._client.admin.command('ping')
            return True
        except Exception:
            return False
    
    # Messages Collection Operations
    
    async def save_message(self, message_data: Dict) -> str:
        """
        Save a message to the database

        Args:
            message_data: Message data to save

        Returns:
            str: Inserted document ID
        """
        try:
            collection = self.collection(COL_MESSAGES)
            now = utcnow()
            fields = {
                key: value for key, value in message_data.items()
                if key not in ("created_at", "updated_at")
            }
            fields["updated_at"] = now
            result = await collection.update_one(
                {"message_id": message_data["message_id"]},
                {"$set": fields, "$setOnInsert": {"created_at": now}},
                upsert=True,
            )
            logger.info(f"Message saved: {message_data['message_id']}")
            return str(result.upserted_id or message_data["message_id"])
        except Exception as e:
            logger.error(f"Error saving message: {e}")
            raise

    async def claim_message(self, message_id: str) -> bool:
        """
        Claim a webhook message ID for processing with a lease.

        Returns True for a new message, or for one whose earlier attempt failed,
        was released, or whose lease expired (the worker crashed). Returns False
        while another attempt holds a live lease and after the message is done.
        """
        try:
            collection = self.collection(COL_MESSAGES)
            now = utcnow()
            lease_until = now + timedelta(seconds=settings.EVENT_LEASE_SECONDS)
            try:
                await collection.insert_one({
                    "message_id": message_id,
                    "direction": DIRECTION_INBOUND,
                    "state": CLAIM_PROCESSING,
                    "lease_until": lease_until,
                    "attempts": 1,
                    "expires_at": now + timedelta(
                        days=settings.INBOUND_MESSAGE_RETENTION_DAYS
                    ),
                    "created_at": now,
                    "updated_at": now,
                })
                return True
            except DuplicateKeyError:
                pass
            reclaimed = await collection.find_one_and_update(
                {
                    "message_id": message_id,
                    "state": {"$in": [CLAIM_PROCESSING, CLAIM_FAILED]},
                    "lease_until": {"$lte": now},
                },
                {
                    "$set": {
                        "state": CLAIM_PROCESSING,
                        "lease_until": lease_until,
                        "updated_at": now,
                    },
                    "$inc": {"attempts": 1},
                },
                return_document=ReturnDocument.AFTER,
            )
            return reclaimed is not None
        except Exception as e:
            logger.error(f"Error claiming message: {e}")
            raise

    async def complete_message(self, message_id: str) -> None:
        """Mark a claimed message as fully processed so it is never claimed again."""
        now = utcnow()
        await self.collection(COL_MESSAGES).update_one(
            {"message_id": message_id},
            {"$set": {"state": CLAIM_DONE, "lease_until": None, "updated_at": now}},
        )

    async def release_message(self, message_id: str) -> None:
        """Give up a claim after a failure so the next delivery can retry it."""
        now = utcnow()
        await self.collection(COL_MESSAGES).update_one(
            {"message_id": message_id, "state": {"$ne": CLAIM_DONE}},
            {"$set": {"state": CLAIM_FAILED, "lease_until": now, "updated_at": now}},
        )
    async def get_message(self, message_id: str) -> Optional[Dict]:
        """
        Retrieve a message by message_id
        
        Args:
            message_id: WhatsApp message ID
            
        Returns:
            dict: Message data or None
        """
        try:
            collection = Database._db.messages
            message = await collection.find_one({"message_id": message_id})
            return message
            
        except Exception as e:
            logger.error(f"Error retrieving message: {e}")
            return None
    
    async def update_message_status(
        self, 
        message_id: str, 
        status: str, 
        timestamp: str
    ) -> bool:
        """
        Update message status
        
        Args:
            message_id: WhatsApp message ID
            status: New status (sent, delivered, read, failed)
            timestamp: Status timestamp
            
        Returns:
            bool: True if updated successfully
        """
        try:
            collection = Database._db.messages
            result = await collection.update_one(
                {"message_id": message_id},
                {
                    "$set": {
                        "status": status,
                        "status_timestamp": timestamp,
                        "updated_at": utcnow()
                    }
                }
            )
            
            if result.modified_count > 0:
                logger.info(f"Message {message_id} status updated to {status}")
                return True
            return False
            
        except Exception as e:
            logger.error(f"Error updating message status: {e}")
            return False
    
    async def update_message_status_by_wamid(
        self,
        wamid: str,
        status: str,
        timestamp: Optional[str] = None,
        errors: Optional[List[Dict]] = None,
        pricing: Optional[Dict] = None,
    ) -> Optional[str]:
        """
        Apply a status webhook to an outbound message found by its wamid.

        Every update is appended to status_history. The stored status only
        changes when app.models.states.next_message_status allows it, so a late
        "sent" never overwrites "delivered".

        Returns:
            The stored status after the update, or None if no outbound
            message has this wamid.
        """
        collection = self.collection(COL_MESSAGES)
        for _ in range(3):
            doc = await collection.find_one({"wamid": wamid})
            if doc is None:
                return None
            current = doc.get("status")
            new_status = next_message_status(current, status)
            now = utcnow()
            update: Dict[str, Any] = {
                "$push": {"status_history": {
                    "status": status,
                    "timestamp": timestamp,
                    "received_at": now,
                    "applied": new_status is not None,
                }},
                "$set": {"updated_at": now},
            }
            if new_status is not None:
                update["$set"]["status"] = new_status
                if timestamp is not None:
                    update["$set"]["status_timestamp"] = timestamp
            if pricing:
                update["$set"]["pricing"] = pricing
            if errors and new_status == MSG_FAILED:
                update["$push"]["errors"] = {"$each": errors}
            # The status condition makes a concurrent update force a re-read.
            result = await collection.update_one(
                {"wamid": wamid, "status": current}, update
            )
            if result.matched_count:
                return new_status or current
        raise RuntimeError("Status update lost repeated races")
    async def get_user_messages(
        self, 
        phone_number: str, 
        limit: int = 50
    ) -> List[Dict]:
        """
        Get messages for a specific user
        
        Args:
            phone_number: User's phone number
            limit: Maximum number of messages to retrieve
            
        Returns:
            list: List of messages
        """
        try:
            collection = Database._db.messages
            cursor = collection.find(
                {"from": phone_number}
            ).sort("created_at", -1).limit(limit)
            
            messages = await cursor.to_list(length=limit)
            return messages
            
        except Exception as e:
            logger.error(f"Error retrieving user messages: {e}")
            return []
    
    # Users Collection Operations
    
    async def save_user(self, user_data: Dict) -> str:
        """
        Save or update user data
        
        Args:
            user_data: User data to save
            
        Returns:
            str: User document ID
        """
        try:
            collection = Database._db.users
            phone_number = user_data.get("phone_number")
            
            # Check if user exists
            existing_user = await collection.find_one({"phone_number": phone_number})
            
            if existing_user:
                # Update existing user
                user_data["updated_at"] = utcnow()
                await collection.update_one(
                    {"phone_number": phone_number},
                    {"$set": user_data}
                )
                logger.info("User updated: %s", mask_phone(phone_number))
                return str(existing_user["_id"])
            else:
                # Insert new user
                user_data["created_at"] = utcnow()
                user_data["updated_at"] = utcnow()
                result = await collection.insert_one(user_data)
                logger.info("User created: %s", mask_phone(phone_number))
                return str(result.inserted_id)
                
        except Exception as e:
            logger.error(f"Error saving user: {e}")
            raise
    
    async def get_user(self, phone_number: str) -> Optional[Dict]:
        """
        Get user by phone number
        
        Args:
            phone_number: User's phone number
            
        Returns:
            dict: User data or None
        """
        try:
            collection = Database._db.users
            user = await collection.find_one({"phone_number": phone_number})
            return user
            
        except Exception as e:
            logger.error(f"Error retrieving user: {e}")
            return None
    
    async def update_user_session(
        self,
        phone_number: str,
        session_data: Dict
    ) -> bool:
        """
        Update user session data
        
        Args:
            phone_number: User's phone number
            session_data: Session data to update
            
        Returns:
            bool: True if updated successfully
        """
        try:
            collection = Database._db.users
            result = await collection.update_one(
                {"phone_number": phone_number},
                {
                    "$set": {
                        "session": session_data,
                        "last_active": utcnow(),
                        "updated_at": utcnow()
                    }
                }
            )
            
            return result.modified_count > 0
            
        except Exception as e:
            logger.error(f"Error updating user session: {e}")
            return False
    
    # Analytics Operations
    
    async def get_message_stats(self) -> Dict:
        """
        Get message statistics
        
        Returns:
            dict: Message statistics
        """
        try:
            collection = Database._db.messages
            
            total_messages = await collection.count_documents({})
            text_messages = await collection.count_documents({"type": "text"})
            image_messages = await collection.count_documents({"type": "image"})
            
            return {
                "total_messages": total_messages,
                "text_messages": text_messages,
                "image_messages": image_messages
            }
            
        except Exception as e:
            logger.error(f"Error getting message stats: {e}")
            return {}
