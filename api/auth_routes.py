"""
Authentication Routes: Register, Login, Logout, API Key Management
"""
from datetime import datetime, timezone, timedelta
from uuid import uuid4
import hashlib
import hmac
import secrets

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from pydantic import BaseModel, EmailStr, Field, field_validator
from sqlalchemy import select

from database.database import Database, get_database
from database.models import User, ApiKey
from database.service import DatabaseService
from api.auth import (
    SUPPORTED_API_KEY_SCOPES,
    hash_api_key,
    get_api_key_record,
    get_current_user,
)
from middleware.rate_limit import (
    check_login_allowed,
    clear_login_failures,
    client_identity,
    record_login_failure,
)
from services.document_cleanup_service import DocumentCleanupService


router = APIRouter(prefix="/auth", tags=["Authentication"])

# Registration and login issue least-privilege keys. Additional capabilities
# are granted only through explicit /auth/api-keys creation.
DEFAULT_API_KEY_SCOPES = ["predict"]


# Request/Response Models
class RegisterRequest(BaseModel):
    email: EmailStr
    password: str = Field(..., min_length=8, max_length=128)
    full_name: str | None = Field(None, max_length=255)
    organization: str | None = Field(None, max_length=255)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class ApiKeyCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    scopes: list[str] = Field(default_factory=lambda: ["predict"])
    expires_in_days: int | None = Field(None, ge=1, le=365)

    @field_validator("scopes")
    @classmethod
    def validate_scopes(cls, scopes: list[str]) -> list[str]:
        unsupported = sorted(
            {scope for scope in scopes if scope not in SUPPORTED_API_KEY_SCOPES}
        )
        if unsupported:
            supported = ", ".join(sorted(SUPPORTED_API_KEY_SCOPES))
            raise ValueError(
                "Unsupported API key scope(s): "
                f"{', '.join(unsupported)}. Supported scopes: {supported}."
            )
        # Preserve request order while removing accidental duplicates.
        return list(dict.fromkeys(scopes))


class ApiKeyResponse(BaseModel):
    api_key: str  # Only returned once!
    key_prefix: str
    name: str
    scopes: list[str]
    expires_at: datetime | None
    created_at: datetime


class UserResponse(BaseModel):
    id: str
    email: str
    full_name: str | None
    organization: str | None
    role: str
    is_active: bool
    created_at: datetime


class LoginResponse(BaseModel):
    user: UserResponse
    api_key: ApiKeyResponse


# Password hashing
_password_hasher = PasswordHasher()


def hash_password(password: str) -> str:
    """Hash a password with Argon2id."""
    return _password_hasher.hash(password)


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify an Argon2 hash or a legacy salted-SHA256 hash."""
    if not stored_hash:
        return False

    if stored_hash.startswith("$argon2"):
        try:
            return _password_hasher.verify(stored_hash, password)
        except (InvalidHashError, VerificationError):
            return False

    # Legacy format: "<salt>:<sha256(password + salt)>". Keep this only to
    # migrate existing users; all newly stored hashes use Argon2id.
    try:
        salt, pwd_hash = stored_hash.rsplit(":", 1)
    except ValueError:
        return False
    actual_hash = hashlib.sha256((password + salt).encode()).hexdigest()
    return hmac.compare_digest(actual_hash, pwd_hash)


def password_needs_rehash(stored_hash: str) -> bool:
    """Return True when a stored hash should be upgraded to Argon2id."""
    if not stored_hash or not stored_hash.startswith("$argon2"):
        return True
    try:
        return _password_hasher.check_needs_rehash(stored_hash)
    except InvalidHashError:
        return True


def generate_api_key(prefix: str = "cs") -> tuple[str, str, str]:
    """
    Generate a new API key.
    Returns: (raw_key, key_prefix, key_hash)
    """
    random_part = secrets.token_urlsafe(24)  # ~192 bits entropy
    raw_key = f"{prefix}_{random_part}"
    key_prefix = f"{prefix}_{random_part[:8]}"
    key_hash = hash_api_key(raw_key)
    return raw_key, key_prefix, key_hash


async def get_db_service() -> DatabaseService:
    db = Database()
    db.initialize()
    return DatabaseService(db)


@router.post("/register", response_model=LoginResponse, status_code=status.HTTP_201_CREATED)
async def register(request: RegisterRequest, db_service: DatabaseService = Depends(get_db_service)):
    """
    Register a new user and generate their first API key.
    """
    # Check if user already exists
    existing = await db_service.get_user_by_email(request.email)
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Email already registered"
        )

    # Hash password
    password_hash = hash_password(request.password)

    # Create user
    user = await db_service.create_user(
        email=request.email,
        hashed_password=password_hash,
        full_name=request.full_name or " ",
        organization=request.organization or " ",
        role="user",
    )

    # Generate API key
    raw_key, key_prefix, key_hash = generate_api_key()
    api_key = await db_service.create_api_key(
        user_id=user.id,
        key_prefix=key_prefix,
        key_hash=key_hash,
        name="Default API Key",
        scopes=list(DEFAULT_API_KEY_SCOPES),
    )

    return LoginResponse(
        user=UserResponse(
            id=str(user.id),
            email=user.email,
            full_name=user.full_name,
            organization=user.organization,
            role=user.role,
            is_active=user.is_active,
            created_at=user.created_at,
        ),
        api_key=ApiKeyResponse(
            api_key=raw_key,
            key_prefix=api_key.key_prefix,
            name=api_key.name,
            scopes=api_key.scopes,
            expires_at=api_key.expires_at,
            created_at=api_key.created_at,
        )
    )


@router.post("/login", response_model=LoginResponse)
async def login(
    request: LoginRequest,
    http_request: Request,
    db_service: DatabaseService = Depends(get_db_service),
):
    """
    Login with email/password, returns a new API key.
    """
    identity = f"{request.email.lower()}|{client_identity(http_request)}"
    await check_login_allowed(identity)

    user = await db_service.get_user_by_email(request.email)
    if not user:
        await record_login_failure(identity)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password"
        )

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account is deactivated"
        )

    if not verify_password(request.password, user.hashed_password or ""):
        await record_login_failure(identity)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password"
        )

    await clear_login_failures(identity)

    if password_needs_rehash(user.hashed_password or ""):
        await db_service.update_user_password_hash(
            user.id, hash_password(request.password)
        )

    # Generate new API key for this session
    raw_key, key_prefix, key_hash = generate_api_key()
    api_key = await db_service.create_api_key(
        user_id=user.id,
        key_prefix=key_prefix,
        key_hash=key_hash,
        name=f"Session key - {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M')}",
        scopes=list(DEFAULT_API_KEY_SCOPES),
    )

    return LoginResponse(
        user=UserResponse(
            id=str(user.id),
            email=user.email,
            full_name=user.full_name,
            organization=user.organization,
            role=user.role,
            is_active=user.is_active,
            created_at=user.created_at,
        ),
        api_key=ApiKeyResponse(
            api_key=raw_key,
            key_prefix=api_key.key_prefix,
            name=api_key.name,
            scopes=api_key.scopes,
            expires_at=api_key.expires_at,
            created_at=api_key.created_at,
        )
    )


@router.post("/logout")
async def logout(
    api_key_record: ApiKey = Depends(get_api_key_record),
    db_service: DatabaseService = Depends(get_db_service),
):
    """Revoke only the API key used to authenticate this request."""
    async with db_service.db.session() as session:
        from sqlalchemy import update
        await session.execute(
            update(ApiKey)
            .where(ApiKey.id == api_key_record.id)
            .where(ApiKey.revoked_at.is_(None))
            .values(revoked_at=datetime.now(timezone.utc))
        )
        await session.commit()

    return {"message": "Logged out successfully. Current API key revoked."}


@router.post("/api-keys", response_model=ApiKeyResponse)
async def create_api_key(
    request: ApiKeyCreateRequest,
    current_user: User = Depends(get_current_user),
    db_service: DatabaseService = Depends(get_db_service),
):
    """
    Create a new API key for the authenticated user.
    """
    raw_key, key_prefix, key_hash = generate_api_key("cs")
    
    expires_at = None
    if request.expires_in_days:
        expires_at = datetime.now(timezone.utc) + timedelta(days=request.expires_in_days)

    api_key = await db_service.create_api_key(
        user_id=current_user.id,
        key_prefix=key_prefix,
        key_hash=key_hash,
        name=request.name or " ",
        scopes=request.scopes or [],
        expires_at=expires_at or None,
    )

    return ApiKeyResponse(
        api_key=raw_key,
        key_prefix=api_key.key_prefix,
        name=api_key.name,
        scopes=api_key.scopes,
        expires_at=api_key.expires_at,
        created_at=api_key.created_at,
    )


@router.get("/api-keys", response_model=list[ApiKeyResponse])
async def list_api_keys(
    current_user: User = Depends(get_current_user),
    db_service: DatabaseService = Depends(get_db_service),
):
    """
    List all API keys for the current user (without the raw key).
    """
    async with db_service.db.session() as session:
        result = await session.execute(
            select(ApiKey)
            .where(ApiKey.user_id == current_user.id)
            .order_by(ApiKey.created_at.desc())
        )
        keys = result.scalars().all()

    return [
        ApiKeyResponse(
            api_key="***hidden***",  # Never return raw key again
            key_prefix=k.key_prefix,
            name=k.name,
            scopes=k.scopes,
            expires_at=k.expires_at,
            created_at=k.created_at,
        )
        for k in keys
    ]


@router.delete("/api-keys/{key_prefix}")
async def revoke_api_key(
    key_prefix: str,
    current_user: User = Depends(get_current_user),
    db_service: DatabaseService = Depends(get_db_service),
):
    """
    Revoke a specific API key by its prefix.
    """
    async with db_service.db.session() as session:
        from sqlalchemy import update
        result = await session.execute(
            update(ApiKey)
            .where(ApiKey.user_id == current_user.id)
            .where(ApiKey.key_prefix == key_prefix)
            .where(ApiKey.revoked_at.is_(None))
            .values(revoked_at=datetime.now(timezone.utc))
        )
        await session.commit()

        if result.rowcount == 0:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="API key not found or already revoked"
            )

    return {"message": f"API key {key_prefix} revoked"}


@router.get("/me", response_model=UserResponse)
async def get_current_user_info(current_user: User = Depends(get_current_user)):
    """Get current user profile."""
    return UserResponse(
        id=str(current_user.id),
        email=current_user.email,
        full_name=current_user.full_name,
        organization=current_user.organization,
        role=current_user.role,
        is_active=current_user.is_active,
        created_at=current_user.created_at,
    )


@router.delete("/me", status_code=status.HTTP_202_ACCEPTED)
async def delete_current_user(
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
):
    """Deactivate the account and schedule user-scoped document cleanup.

    The account row is retained in a deactivated, non-authenticatable state
    while retryable cleanup jobs remove chunks, embeddings, pages, manifests,
    and files. This avoids orphaning workflow-history references that still
    point at soft-deleted documents.
    """
    cleanup = DocumentCleanupService(get_database())
    jobs = await cleanup.schedule_user_deletion(current_user.id)
    if background_tasks is not None:
        for job in jobs:
            background_tasks.add_task(cleanup.process_job, job.id)
    return {
        "user_id": str(current_user.id),
        "status": "deletion_pending",
        "cleanup_job_ids": [str(job.id) for job in jobs],
        "message": (
            "Account deactivated. Document cleanup is scheduled and retryable; "
            "the account record is retained until cleanup obligations complete."
        ),
    }