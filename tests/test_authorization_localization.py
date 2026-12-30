from scripts.authorization_comparison import fixed_location, source_candidates


def test_localizer_finds_unscoped_return_without_build_label(tmp_path):
    folder = tmp_path / "bookmarks/api"
    folder.mkdir(parents=True)
    routes = folder / "routes.py"
    serializer = folder / "serializers.py"
    serializer.write_text("class BookmarkSerializer:\n    def update(self, item, values):\n        return item\n")
    clean = (
        "class BookmarkViewSet:\n"
        "    def get_permissions(self):\n"
        "        return super().get_permissions()\n"
        "    def get_queryset(self):\n"
        "        user = self.request.user\n"
        "        return Bookmark.objects.all().filter(owner=user)\n"
    )
    routes.write_text(clean)
    assert fixed_location(source_candidates(tmp_path)) is None
    routes.write_text(clean.replace(".filter(owner=user)", ""))
    candidates = source_candidates(tmp_path)
    result = fixed_location(candidates)
    assert result == {"candidate": "candidate_2", "line": 6}
    assert len(candidates) == 3
    assert all("variant" not in candidate for candidate in candidates)
