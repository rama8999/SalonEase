import os
from itsdangerous import URLSafeTimedSerializer

secret_key = os.getenv('TOKEN_SECRET', 'code@123')


def endata(data):
    serializer = URLSafeTimedSerializer(secret_key)
    return serializer.dumps(data)


def dndata(data, max_age=900):
    """Decode a token. Raises SignatureExpired / BadSignature if invalid (default valid for 15 minutes)."""
    serializer = URLSafeTimedSerializer(secret_key)
    return serializer.loads(data, max_age=max_age)
