import sys
from pathlib import Path

# 将项目根目录加入 sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from app.memory.store import (
    init_memory_db,
    get_all_memories,
    delete_memory,
)

def main():

    init_memory_db()

    memories = get_all_memories()

    print("\n========== LONG TERM MEMORY ==========\n")

    if not memories:
        print("当前没有长期记忆。")
        return

    for item in memories:

        print(f"ID: {item['id']}")
        print(f"Category: {item['category']}")
        print(f"Memory: {item['memory']}")
        print(f"Keywords: {item['keywords']}")
        print(f"Updated: {item['updated_at']}")
        print("-" * 50)


if __name__ == "__main__":
    main()