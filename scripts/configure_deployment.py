"""Generate local deployment credentials without printing secrets or overwriting them."""

import json
import os
import secrets
from pathlib import Path

root = Path(__file__).resolve().parents[1]
env = root / ".env"
s3_file = root / "deploy/secrets/s3.json"
if env.exists() or s3_file.exists():
    raise SystemExit("Existing configuration found; refusing to overwrite credentials.")
s3_file.parent.mkdir(parents=True, exist_ok=True)
os.chmod(s3_file.parent, 0o700)
values = {
    name: secrets.token_hex(32)
    for name in ("POSTGRES_PASSWORD", "S3_ACCESS_KEY", "S3_SECRET_KEY", "API_KEY", "ADMIN_API_KEY")
}
values.update(S3_BUCKET="open-timemachine", S3_REGION="us-east-1")
for path, content in [
    (env, "".join(f"{k}={v}\n" for k, v in values.items())),
    (
        s3_file,
        json.dumps(
            {
                "identities": [
                    {
                        "name": "otm",
                        "credentials": [
                            {"accessKey": values["S3_ACCESS_KEY"], "secretKey": values["S3_SECRET_KEY"]}
                        ],
                        "actions": ["Admin", "Read", "Write", "List", "Tagging"],
                    }
                ]
            }
        ),
    ),
]:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        stream.write(content)
print("Created .env and deploy/secrets/s3.json. Keep both private and back them up securely.")
