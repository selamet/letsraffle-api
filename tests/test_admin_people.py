"""
People-centric admin views: global search, people table, person profile,
company domains and the unsubscribe list
"""

from app.models import Draw, EmailUnsubscribe, Participant, User
from app.services import admin_service
from app.services.admin_service import PeopleFilters
from tests.helpers import seed_admin_data


def _seed_companies(db):
    draw = Draw(status="completed")
    db.add(draw)
    db.flush()
    db.add_all([
        Participant(draw_id=draw.id, first_name="Zeynep", last_name="T", email="zeynep@trendyol.com"),
        Participant(draw_id=draw.id, first_name="Mert", last_name="T", email="Mert@Trendyol.com"),
        Participant(draw_id=draw.id, first_name="Ece", last_name="G", email="ece@gmail.com"),
    ])
    db.commit()
    return draw


def test_people_aggregate_joined_and_organized_by_email(test_db):
    seed_admin_data(test_db)
    rows = {r.email: r for r in admin_service.list_people(test_db, PeopleFilters(), 1).items}
    ayse = rows["ayse@example.com"]
    assert (ayse.joined, ayse.organized, ayse.total) == (1, 1, 2)
    assert ayse.user_id is not None and ayse.name == "Cem Öz"
    assert rows["can@example.com"].joined == 0 and rows["ali@example.com"].user_id is None


def test_people_sort_and_kind_filters(test_db):
    seed_admin_data(test_db)
    items = admin_service.list_people(test_db, PeopleFilters(sort="total"), 1).items
    assert items[0].email == "ayse@example.com"
    organizers = admin_service.list_people(test_db, PeopleFilters(kind="organizers"), 1).items
    assert [r.email for r in organizers] == ["ayse@example.com"]
    guests = {r.email for r in admin_service.list_people(test_db, PeopleFilters(kind="guests"), 1).items}
    assert "ali@example.com" in guests and "ayse@example.com" not in guests


def test_domains_group_companies_and_hide_personal(test_db):
    _seed_companies(test_db)
    domains = [d.domain for d in admin_service.list_domains(test_db).items]
    assert "trendyol.com" in domains and "gmail.com" not in domains
    trendyol = next(d for d in admin_service.list_domains(test_db, q="@trendyol").items)
    assert trendyol.people == 2
    every = [d.domain for d in admin_service.list_domains(test_db, companies_only=False).items]
    assert "gmail.com" in every


def test_search_finds_people_draws_and_domains(test_db):
    a, b = seed_admin_data(test_db)
    r = admin_service.search_all(test_db, "bora")
    assert [p.email for p in r.people] == ["bora@example.com"]
    assert [d.id for d in r.draws] == [a.id]
    r = admin_service.search_all(test_db, f"#{b.id}")
    assert b.id in [d.id for d in r.draws]
    assert "example.com" in [d.domain for d in admin_service.search_all(test_db, "@example.com").domains]


def test_pages_render(admin_client, test_db):
    a, _ = seed_admin_data(test_db)
    _seed_companies(test_db)
    test_db.add(EmailUnsubscribe(email="ali@example.com"))
    test_db.commit()

    html = admin_client.get("/admin/search", params={"q": "ayse"}).text
    assert "ayse@example.com" in html and f'href="/admin/draws/{a.id}"' in html
    assert "En az 2" in admin_client.get("/admin/search", params={"q": "a"}).text

    html = admin_client.get("/admin/persons", params={"sort": "joined", "domain": "trendyol.com"}).text
    assert "zeynep@trendyol.com" in html and "mert@trendyol.com" in html and "ece@gmail.com" not in html

    html = admin_client.get("/admin/person", params={"email": "AYSE@example.com"}).text
    assert "Kullanıcı #" in html and f'href="/admin/draws/{a.id}"' in html
    assert admin_client.get("/admin/person", params={"email": "nobody@x.io"}).status_code == 404

    html = admin_client.get("/admin/domains").text
    assert "@trendyol.com" in html and "@gmail.com" not in html
    html = admin_client.get("/admin/domains/trendyol.com").text
    assert "zeynep@trendyol.com" in html
    assert admin_client.get("/admin/domains/nope.example").status_code == 404

    html = admin_client.get("/admin/unsubscribes").text
    assert "ali@example.com" in html

    html = admin_client.get("/admin").text
    assert 'href="/admin/unsubscribes"' in html and "@trendyol.com" in html


def test_new_pages_survive_bad_query_values(admin_client, test_db):
    seed_admin_data(test_db)
    for url, params in (
        ("/admin/persons", {"sort": "x", "kind": "y", "page": "abc"}),
        ("/admin/persons", {"q": "%_\\", "page": "-1"}),
        ("/admin/domains", {"companies": "maybe", "sort": "?", "page": "999"}),
        ("/admin/search", {"q": "9" * 300}),
        ("/admin/unsubscribes", {"page": "zz"}),
    ):
        assert admin_client.get(url, params=params).status_code == 200, (url, params)


def test_new_pages_require_admin(client, admin_env):
    for url in ("/admin/search?q=ab", "/admin/persons", "/admin/person?email=a@b.c", "/admin/domains", "/admin/unsubscribes"):
        r = client.get(url, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/admin/login", url
