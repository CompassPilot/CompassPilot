"""A destination followed from another navigation system (NavigationOwner.follow / unfollow).

Used by Follow Rivian Navigation: openpilot/starpilot/car/rivian/nav_sync/handoff.py.
"""

import pytest

from openpilot.starpilot.navigation.owner import ConflictError, NavigationOwner, ValidationError
from openpilot.starpilot.navigation.owner import destination as place_record

HOME = {"name": "Home", "latitude": 45.5, "longitude": -122.6}


def navigation(tmp_path, enabled=True) -> NavigationOwner:
  owner = NavigationOwner(tmp_path / "navigation", runtime_source=lambda: None, transient_root=tmp_path / "boot")
  if enabled:
    owner.configure({"enabled": True, "token": "pk.test"}, owner.read()["revision"], True)
  return owner


def destination(owner):
  return owner.read_routing()["destination"]


def choose(owner, name, latitude, longitude):
  owner.select({"name": name, "latitude": latitude, "longitude": longitude}, owner.read()["revision"], True)


def end_navigation(owner):
  owner.clear(owner.read()["revision"], True)


def test_follow_keeps_the_name_marks_the_source_and_stays_out_of_recents(tmp_path):
  owner = navigation(tmp_path)
  choose(owner, "Earlier pick", 10.0, 10.0)
  end_navigation(owner)
  recents = owner.read()["recents"]
  assert [row["name"] for row in recents] == ["Earlier pick"]
  result = owner.follow(HOME, owner.read()["revision"], True, source="rivian")
  assert result["destination"]["name"] == "Home" and result["destination"]["source"] == "rivian"
  assert (result["destination"]["latitude"], result["destination"]["longitude"]) == (45.5, -122.6)
  assert owner.read()["recents"] == recents, "a followed stop is the Rivian's choice, not a place the driver picked here"
  # the mark is saved, so navigationd, Galaxy and a restarted bridge (other processes) all see it
  again = NavigationOwner(tmp_path / "navigation", runtime_source=lambda: None, transient_root=tmp_path / "boot")
  assert again.read_routing()["destination"]["source"] == "rivian" and again.snapshot()["destination"]["source"] == "rivian"


def test_a_destination_chosen_in_starpilot_never_carries_the_mark(tmp_path):
  owner = navigation(tmp_path)
  owner.follow(HOME, owner.read()["revision"], True, source="rivian")
  # the same place, picked by hand, even by a client that sends the mark back
  owner.select(dict(HOME, source="rivian"), owner.read()["revision"], True)
  assert "source" not in destination(owner)
  owner.favorite(dict(HOME, source="rivian"), owner.read()["revision"], True)
  assert all("source" not in row for row in owner.read()["favorites"])
  owner.select_favorite(owner.read()["favorites"][0]["id"], owner.read()["revision"], True)
  assert "source" not in destination(owner)


def test_follow_respects_the_owners_rules(tmp_path):
  off = navigation(tmp_path / "off", enabled=False)
  with pytest.raises(ValidationError):
    off.follow(HOME, off.read()["revision"], True, source="rivian")
  owner = navigation(tmp_path)
  revision = owner.read()["revision"]
  with pytest.raises(ValidationError):
    owner.follow(HOME, revision, True, source="tesla")
  with pytest.raises(ValidationError):
    owner.follow({"name": "", "latitude": 45.5, "longitude": -122.6}, revision, True, source="rivian")
  with pytest.raises(PermissionError):
    owner.follow(HOME, revision, lambda: False, source="rivian")
  with pytest.raises(ConflictError):
    owner.follow(HOME, "stale", True, source="rivian")
  assert destination(owner) is None and owner.read()["revision"] == revision, "a refused write changes nothing"


def test_unfollow_only_ends_a_followed_destination(tmp_path):
  owner = navigation(tmp_path)
  with pytest.raises(ConflictError):
    owner.unfollow(owner.read()["revision"], True, source="rivian")
  owner.follow(HOME, owner.read()["revision"], True, source="rivian")
  with pytest.raises(PermissionError):
    owner.unfollow(owner.read()["revision"], lambda: False, source="rivian")
  with pytest.raises(ConflictError):
    owner.unfollow("stale", True, source="rivian")
  assert destination(owner)["name"] == "Home"
  choose(owner, "By hand", 10.0, 10.0)
  with pytest.raises(ConflictError):
    owner.unfollow(owner.read()["revision"], True, source="rivian")
  assert destination(owner)["name"] == "By hand"
  owner.follow(HOME, owner.read()["revision"], True, source="rivian")
  assert owner.unfollow(owner.read()["revision"], True, source="rivian")["destination"] is None


def test_a_search_result_chosen_after_a_followed_destination_is_not_ended_by_unfollow(tmp_path):
  # a place picked from search results is held outside the saved settings; it too replaces the followed one
  owner = navigation(tmp_path)
  owner.follow(HOME, owner.read()["revision"], True, source="rivian")
  picked = place_record({"name": "Search result", "latitude": 10.0, "longitude": 10.0})
  owner._change(lambda doc: doc.update(destination=None, routeChoice=0), owner.read()["revision"], True, active_destination=picked)   # select_place
  assert destination(owner)["name"] == "Search result" and destination(owner).get("temporary")
  with pytest.raises(ConflictError):
    owner.unfollow(owner.read()["revision"], True, source="rivian")
  assert destination(owner)["name"] == "Search result"
  owner.follow(HOME, owner.read()["revision"], True, source="rivian")
  assert destination(owner)["name"] == "Home" and "temporary" not in destination(owner), "the Rivian's next stop replaces it"
