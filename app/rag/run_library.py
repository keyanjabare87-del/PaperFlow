import sys
from pathlib import Path

# 将项目根目录加入 sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from app.rag.registry import initialize_registry, list_papers
from app.rag.library_manager import add_pdf, remove_paper, update_pdf


def main():
    initialize_registry()

    while True:
        print("\n========== Paper Library ==========")
        print("1. Import PDF")
        print("2. List papers")
        print("3. Delete paper")
        print("4. Update paper")
        print("5. Exit")

        choice = input("选择操作: ").strip()

        if choice == "1":
            path = input("PDF 路径: ").strip().strip('"')
            category = input("Category: ").strip()

            result = add_pdf(
                path,
                category=category,
            )

            print(result)

        elif choice == "2":
            keyword = input("搜索关键词（留空显示全部）: ").strip()

            papers = list_papers(keyword=keyword)

            for paper in papers:
                print("-" * 50)
                print("ID:", paper["paper_id"])
                print("Title:", paper["title"])
                print("Authors:", paper["authors"])
                print("Year:", paper["year"])
                print("Category:", paper["category"])
                print("Path:", paper["source_path"])

        elif choice == "3":
            paper_id = input("Paper ID: ").strip()

            confirm = input("确认删除？(y/n): ").strip().lower()

            if confirm == "y":
                print(remove_paper(paper_id))

        elif choice == "4":
            paper_id = input("Paper ID: ").strip()
            new_path = input(
                "新的 PDF 路径（直接回车使用原路径）: "
            ).strip().strip('"')

            print(update_pdf(
                paper_id,
                new_path or None
            ))

        elif choice == "5":
            break


if __name__ == "__main__":
    main()