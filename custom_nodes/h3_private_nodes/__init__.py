"""Registration surface for the H3 private ComfyUI nodes."""

from .nodes import (
    PrivateMemoryAssetLoad,
    PrivateProgressBridge,
    PrivateVideoStreamOutput,
)


NODE_CLASS_MAPPINGS = {
    "PrivateMemoryAssetLoad": PrivateMemoryAssetLoad,
    "PrivateProgressBridge": PrivateProgressBridge,
    "PrivateVideoStreamOutput": PrivateVideoStreamOutput,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "PrivateMemoryAssetLoad": "H3 Private Memory Asset Load",
    "PrivateProgressBridge": "H3 Private Progress Bridge",
    "PrivateVideoStreamOutput": "H3 Private Video Stream Output",
}

__all__ = ["NODE_CLASS_MAPPINGS", "NODE_DISPLAY_NAME_MAPPINGS"]
