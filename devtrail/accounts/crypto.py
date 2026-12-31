from cryptography.fernet import Fernet
from django.conf import settings


def get_fernet():
    return Fernet(settings.FERNET_KEY.encode())


def encrypt_token(token: str) -> str:
    return get_fernet().encrypt(token.encode()).decode()


def decrypt_token(encrypted: str) -> str:
    return get_fernet().decrypt(encrypted.encode()).decode()
