"""mvc MVC application."""
from pathlib import Path

from controllers.Home import Home

from aurora import Aurora

app = Aurora(views_directory=Path(__file__).resolve().parent / "views",
             statics_directory=Path(__file__).resolve().parent / "statics")
app.route("/", Home)
