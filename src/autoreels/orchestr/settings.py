import os
import re
import stat
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import BaseModel, SecretStr, model_validator
from .registered_editor import RegisteredEditorConfig


class Settings(BaseModel):
    root: Path
    port: int = 8765
    no_browser: bool = False
    synthetic_jobs: bool = False
    local_intake: bool = False  # Explicit trusted local synthetic intake profile only.
    local_library: bool = False  # Separate synthetic multi-source storage profile.
    local_library_model_dir: Path | None = None  # Trusted explicit synthetic bootstrap only.
    synthetic_editor: bool = False
    registered_editor: RegisteredEditorConfig | None = None
    private_origin: str | None = None
    owner_digest: SecretStr | None = None

    @model_validator(mode="after")
    def validate_private(self):
        if (self.private_origin is None) != (self.owner_digest is None):
            raise ValueError("private origin and owner digest must be configured together")
        if self.local_library and (not self.local_intake or self.registered_editor is not None
                or self.synthetic_jobs or self.synthetic_editor):
            raise ValueError("library requires isolated private intake without legacy workers")
        if self.local_library_model_dir is not None:
            model = self.local_library_model_dir
            if (not self.local_library or not model.is_absolute() or model != model.resolve()
                    or not model.is_dir() or model.is_relative_to(self.root.resolve())
                    or self.root.resolve().is_relative_to(model)):
                raise ValueError("library controls require a separate trusted model directory")
        if self.local_intake and (os.name != "posix" or self.private_origin != f"https://127.0.0.1:{self.port}"):
            raise ValueError("local intake requires explicit POSIX loopback HTTPS")
        if self.registered_editor is not None and self.registered_editor.profile == "local-pipeline-v1":
            raise ValueError("full pipeline requires explicit private fixture control")
        if self.registered_editor is not None and self.registered_editor.profile == "autocut-v1" and self.private_origin is None:
            raise ValueError("Autocut pilot requires private HTTPS")
        if self.private_origin is not None:
            u = urlsplit(self.private_origin)
            if (u.scheme != "https" or not u.hostname or u.username or u.password
                    or u.path or u.query or u.fragment
                    or self.private_origin != "https://" + u.netloc
                    or not re.fullmatch(r"[a-z0-9][a-z0-9.-]*(?::[0-9]{1,5})?", u.netloc)
                    or (u.port is not None and not 1 <= u.port <= 65535)):
                raise ValueError("private origin must be a canonical HTTPS origin")
            if not re.fullmatch(r"[0-9a-f]{64}", self.owner_digest.get_secret_value()):
                raise ValueError("invalid owner password digest")
        return self

    @classmethod
    def from_env(
        cls,
        root_override: str | None = None,
        port: int = 8765,
        no_browser: bool = False,
        private_origin: str | None = None,
        owner_digest_file: str | None = None,
        synthetic_jobs: bool = False,
        synthetic_editor: bool = False,
    ) -> "Settings":
        root = root_override or os.environ.get("AUTOREELS_ROOT", "~/Documents/autoreels")
        digest = None
        if owner_digest_file is not None:
            path = Path(owner_digest_file).expanduser()
            if path.is_symlink() or not path.is_file():
                raise ValueError("owner digest must be a regular file")
            mode = path.stat().st_mode
            if os.name == "posix" and mode & (stat.S_IRWXG | stat.S_IRWXO):
                raise ValueError("owner digest file must not be accessible to group or others")
            digest = SecretStr(path.read_text(encoding="ascii").strip())
        return cls(root=Path(root).expanduser().resolve(), port=port, no_browser=no_browser,
                   private_origin=private_origin, owner_digest=digest, synthetic_jobs=synthetic_jobs, synthetic_editor=synthetic_editor)


settings = Settings.from_env()
