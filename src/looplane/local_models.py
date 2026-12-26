"""Local model picker metadata. Load HTTP clients only for local discovery."""

from dataclasses import dataclass


@dataclass(frozen=True)
class LocalModel:
    provider: str
    alias: str
    label: str
    missing: str

    @property
    def backend(self):
        if self.provider == "muse-local":
            from looplane import muse_local

            return muse_local
        from looplane import qwen4_local

        return qwen4_local

    @property
    def model(self) -> str:
        return self.backend.MODEL_ID

    @property
    def key(self) -> str:
        return f"{self.provider}/{self.model}"

    def installed(self) -> bool:
        return self.backend.installed()


LOCAL_MODELS = {
    "muse-local": LocalModel(
        "muse-local",
        "muse",
        "Muse Glimmer 1.5 · Local (Metal)",
        "Muse Glimmer 1.5 is not installed",
    ),
    "qwen4-local": LocalModel(
        "qwen4-local",
        "qwen4",
        "Qwen4 35B-A3B · Local (Metal)",
        "Qwen4 requires llama-server and GGUF · set LOOPLANE_QWEN4_MODEL to the first shard",
    ),
}
