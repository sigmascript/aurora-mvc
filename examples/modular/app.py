"""modular modular MVC application."""
from pathlib import Path

from apps.blog.controllers.Blog import Blog
from apps.home.controllers.Home import Home

from aurora import Aurora

# aurora:imports

ROOT = Path(__file__).resolve().parent
# Shared templates live in views/; app templates are namespaced logically.
app = Aurora(
    views_directory=ROOT / "views",
    view_namespaces={
        "home": ROOT / "apps" / "home" / "views",
        "blog": ROOT / "apps" / "blog" / "views",
        # aurora:views
    },
    statics_directory=ROOT / "statics",
)
app.route("/", Home)
app.route("/blog/", Blog)
# aurora:routes
