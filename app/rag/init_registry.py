import sys
from pathlib import Path

# 将项目根目录加入 sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from app.rag.registry import initialize_registry

initialize_registry()

print("Paper Registry initialized.")