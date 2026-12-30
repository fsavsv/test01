"""下位机协议模拟器：上传协议文档 -> 生成协议定义 -> 自动应答上位机。"""

__version__ = "0.1.0"

from .engine import Engine
from .spec import Spec, SpecError, load_spec

__all__ = ["Engine", "Spec", "SpecError", "load_spec", "__version__"]
