"""
为整个工程提供统一得绝对路径
"""
import os


def get_project_root() -> str:
    current_file = os.path.abspath(__file__)
    current_dir = os.path.dirname(current_file)
    project_root = os.path.dirname(current_dir)
    return project_root


def get_abs_path(relative_path) -> str:
    relative_path = os.fsdecode(relative_path)
    if relative_path.startswith("database/") and relative_path.endswith(".db"):
        database_root = os.getenv("INSIGHTFORGE_DATABASE_DIR")
        if database_root:
            return os.path.join(database_root, os.path.basename(relative_path))
    project_root = get_project_root()
    return os.path.join(project_root, relative_path)

if __name__ == "__main__":
    print(get_abs_path("config/config.txt"))