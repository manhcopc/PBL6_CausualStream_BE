"""Provision a verified local account without SMTP; run from the Backend root."""

import argparse
from getpass import getpass
from uuid import uuid4

from sqlalchemy import select

from app.database.session import SessionLocal
from app.models.user import UserModel
from app.services.local_auth import hash_password, normalize_email, utcnow


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--email", required=True)
    args = parser.parse_args()
    email = normalize_email(args.email)
    password = getpass("New password (at least 12 characters): ")
    if password != getpass("Confirm password: "):
        parser.error("Passwords differ")
    password_hash = hash_password(password)
    with SessionLocal() as db:
        user = db.scalar(select(UserModel).where(UserModel.email_normalized == email))
        if user is not None:
            if user.password_hash:
                parser.error("Account already has a password; use the email reset flow")
        else:
            now = utcnow()
            user = UserModel(id=str(uuid4()), email_normalized=email,
                             status="pending", created_at=now, updated_at=now)
            db.add(user)
        user.password_hash = password_hash
        user.email_verified_at = utcnow()
        user.status = "active"
        user.updated_at = utcnow()
        db.commit()
        print(f"Account ready: {email} (id={user.id})")


if __name__ == "__main__":
    main()
