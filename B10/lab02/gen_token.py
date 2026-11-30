import os
import time
import jwt

secret = os.environ["JWT_SECRET"]

valid_token = jwt.encode(
    {"sub": "user-123", "exp": int(time.time()) + 3600},
    secret,
    algorithm="HS256",
)

expired_token = jwt.encode(
    {"sub": "user-123", "exp": int(time.time()) - 10},
    secret,
    algorithm="HS256",
)

print("VALID_TOKEN=" + valid_token)
print("EXPIRED_TOKEN=" + expired_token)