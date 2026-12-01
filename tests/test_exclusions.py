"""
"Must not draw each other" pairs: algorithm, manual draw payload, organizer endpoints, execution.
"""

import random
from collections import Counter

import pytest

from app.core.exceptions import ExclusionConflictError
from app.models.draw import Draw, DrawExclusion, DrawResult, DrawStatus, DrawType, Participant
from app.services import matching
from app.services.draw_service import DrawService


def _valid(assignment, ids, pairs):
    excluded = matching.normalize_pairs(pairs)
    return (
        sorted(assignment) == sorted(ids)
        and sorted(assignment.values()) == sorted(ids)
        and all(g != r and frozenset((g, r)) not in excluded for g, r in assignment.items())
    )


class TestMatching:
    def test_respects_pairs_in_both_directions(self):
        ids = list(range(1, 7))
        pairs = [(1, 2), (3, 4), (5, 6)]
        for seed in range(200):
            assert _valid(matching.assign(ids, pairs, random.Random(seed)), ids, pairs)

    def test_three_people_with_a_pair_is_impossible(self):
        assert not matching.is_feasible([1, 2, 3], [(1, 2)])
        assert matching.assign([1, 2, 3], [(1, 2)]) is None

    def test_four_people_two_couples_is_possible(self):
        assert matching.is_feasible([1, 2, 3, 4], [(1, 2), (3, 4)])

    def test_someone_excluded_from_everyone_is_impossible(self):
        assert not matching.is_feasible([1, 2, 3, 4], [(1, 2), (1, 3), (1, 4)])

    def test_tight_constraints_still_found(self):
        # Two groups of four who may only give across groups.
        a, b = [1, 2, 3, 4], [5, 6, 7, 8]
        pairs = [(x, y) for group in (a, b) for i, x in enumerate(group) for y in group[i + 1:]]
        result = matching.assign(a + b, pairs, random.Random(1))
        assert _valid(result, a + b, pairs)

    def test_large_draw_with_many_couples(self):
        ids = list(range(1, 101))
        pairs = [(i, i + 1) for i in range(1, 100, 2)]
        assert _valid(matching.assign(ids, pairs, random.Random(3)), ids, pairs)

    def test_choice_is_spread_out(self):
        ids, pairs = [1, 2, 3, 4, 5], [(1, 2)]
        receivers = Counter(matching.assign(ids, pairs, random.Random(seed))[1] for seed in range(600))
        assert set(receivers) == {3, 4, 5}
        assert min(receivers.values()) > 120


def _draw(db, names, status=DrawStatus.ACTIVE.value, creator_id=None, code="EXC_1"):
    draw = Draw(creator_id=creator_id, status=status, draw_type=DrawType.DYNAMIC.value, language="TR", invite_code=code)
    db.add(draw)
    db.flush()
    people = [Participant(draw_id=draw.id, first_name=n, last_name="X", email=f"{n.lower()}@test.com") for n in names]
    db.add_all(people)
    db.commit()
    return draw, people


class TestDrawService:
    def test_execute_honours_pairs(self, test_db):
        draw, people = _draw(test_db, ["A", "B", "C", "D", "E", "F"])
        a, b, c, d = (p.id for p in people[:4])
        test_db.add_all([
            DrawExclusion(draw_id=draw.id, participant_a_id=a, participant_b_id=b),
            DrawExclusion(draw_id=draw.id, participant_a_id=c, participant_b_id=d),
        ])
        test_db.commit()
        results = DrawService(test_db).execute_draw(draw.id)
        pairs = {(r.giver_participant_id, r.receiver_participant_id) for r in results}
        assert not pairs & {(a, b), (b, a), (c, d), (d, c)}
        assert len(results) == 6

    def test_execute_raises_when_impossible(self, test_db):
        draw, people = _draw(test_db, ["A", "B", "C"])
        test_db.add(DrawExclusion(draw_id=draw.id, participant_a_id=people[0].id, participant_b_id=people[1].id))
        test_db.commit()
        with pytest.raises(ExclusionConflictError):
            DrawService(test_db).execute_draw(draw.id)


class TestManualDrawPayload:
    PEOPLE = [{"firstName": n, "lastName": "X", "email": f"{n.lower()}@test.com"} for n in ["Ali", "Bora", "Cem", "Deniz"]]

    def test_pairs_are_saved_by_index(self, client, test_db):
        response = client.post("/api/v1/draws/manual", json={"participants": self.PEOPLE, "exclusions": [[0, 1], [2, 3]]})
        assert response.status_code == 201
        draw_id = response.json()["drawId"]
        ids = {p.first_name: p.id for p in test_db.query(Participant).filter(Participant.draw_id == draw_id)}
        rows = {(r.participant_a_id, r.participant_b_id) for r in test_db.query(DrawExclusion).filter(DrawExclusion.draw_id == draw_id)}
        assert rows == {tuple(sorted((ids["Ali"], ids["Bora"]))), tuple(sorted((ids["Cem"], ids["Deniz"])))}

    def test_impossible_pairs_are_rejected(self, client):
        response = client.post("/api/v1/draws/manual", json={"participants": self.PEOPLE[:3], "exclusions": [[0, 1]]})
        assert response.status_code == 422
        assert "exclusions_impossible" in response.text

    @pytest.mark.parametrize("pair", [[0, 0], [0, 9], [1]])
    def test_bad_pairs_are_rejected(self, client, pair):
        response = client.post("/api/v1/draws/manual", json={"participants": self.PEOPLE, "exclusions": [pair]})
        assert response.status_code == 422

    def test_without_pairs_nothing_changes(self, client, test_db):
        response = client.post("/api/v1/draws/manual", json={"participants": self.PEOPLE})
        assert response.status_code == 201
        assert test_db.query(DrawExclusion).count() == 0


class TestOrganizerEndpoints:
    def _setup(self, db, user, names=("Org", "Bora", "Cem")):
        return _draw(db, list(names), creator_id=user.id)

    def test_add_list_and_delete(self, client, auth_headers, test_db, test_user):
        draw, people = self._setup(test_db, test_user, ("Org", "Bora", "Cem", "Deniz"))
        response = client.post(
            f"/api/v1/draws/{draw.id}/exclusions", headers=auth_headers,
            json={"participantIds": [people[2].id, people[1].id]},
        )
        assert response.status_code == 201
        body = response.json()
        assert body["exclusion"]["participantIds"] == sorted([people[1].id, people[2].id])
        assert body["exclusionsFeasible"] is True

        # Adding the same pair again is harmless.
        again = client.post(f"/api/v1/draws/{draw.id}/exclusions", headers=auth_headers,
                            json={"participantIds": [people[1].id, people[2].id]})
        assert again.json()["exclusion"]["id"] == body["exclusion"]["id"]

        detail = client.get(f"/api/v1/draws/{draw.invite_code}", headers=auth_headers).json()
        assert detail["exclusions"] == [body["exclusion"]]
        assert detail["exclusionsFeasible"] is True

        gone = client.delete(f"/api/v1/draws/{draw.id}/exclusions/{body['exclusion']['id']}", headers=auth_headers)
        assert gone.status_code == 204
        assert client.get(f"/api/v1/draws/{draw.invite_code}", headers=auth_headers).json()["exclusions"] == []

    def test_infeasible_pair_is_kept_but_reported_and_blocks_running(self, client, auth_headers, test_db, test_user):
        draw, people = self._setup(test_db, test_user)
        response = client.post(f"/api/v1/draws/{draw.id}/exclusions", headers=auth_headers,
                               json={"participantIds": [people[1].id, people[2].id]})
        assert response.status_code == 201
        assert response.json()["exclusionsFeasible"] is False
        run = client.post(f"/api/v1/draws/{draw.id}/execute", headers=auth_headers)
        assert run.status_code == 400
        assert run.json()["detail"] == "exclusions_impossible"
        assert test_db.get(Draw, draw.id).status == DrawStatus.ACTIVE.value

    def test_only_the_organizer(self, client, second_auth_headers, test_db, test_user):
        draw, people = self._setup(test_db, test_user)
        response = client.post(f"/api/v1/draws/{draw.id}/exclusions", headers=second_auth_headers,
                               json={"participantIds": [people[1].id, people[2].id]})
        assert response.status_code == 403

    def test_participants_must_belong_to_the_draw(self, client, auth_headers, test_db, test_user):
        draw, people = self._setup(test_db, test_user)
        other, others = _draw(test_db, ["Z1", "Z2"], code="EXC_2")
        response = client.post(f"/api/v1/draws/{draw.id}/exclusions", headers=auth_headers,
                               json={"participantIds": [people[1].id, others[0].id]})
        assert response.status_code == 404

    def test_same_person_twice_is_rejected(self, client, auth_headers, test_db, test_user):
        draw, people = self._setup(test_db, test_user)
        response = client.post(f"/api/v1/draws/{draw.id}/exclusions", headers=auth_headers,
                               json={"participantIds": [people[1].id, people[1].id]})
        assert response.status_code == 422

    def test_completed_draw_cannot_change(self, client, auth_headers, test_db, test_user):
        draw, people = self._setup(test_db, test_user)
        draw.status = DrawStatus.COMPLETED.value
        test_db.commit()
        response = client.post(f"/api/v1/draws/{draw.id}/exclusions", headers=auth_headers,
                               json={"participantIds": [people[1].id, people[2].id]})
        assert response.status_code == 400

    def test_removing_a_participant_removes_their_pairs(self, client, auth_headers, test_db, test_user):
        draw, people = self._setup(test_db, test_user, ("Org", "Bora", "Cem", "Deniz"))
        client.post(f"/api/v1/draws/{draw.id}/exclusions", headers=auth_headers,
                    json={"participantIds": [people[1].id, people[2].id]})
        response = client.delete(f"/api/v1/draws/{draw.id}/participants/{people[1].id}", headers=auth_headers)
        assert response.status_code == 204
        assert test_db.query(DrawExclusion).count() == 0


class TestScheduledDraw:
    def test_blocked_draw_is_skipped_and_organizer_told(self, test_db, test_user, monkeypatch):
        from datetime import datetime, timedelta, timezone
        from app.tasks import draw as draw_tasks

        draw, people = _draw(test_db, ["Org", "Bora", "Cem"], creator_id=test_user.id)
        draw.draw_date = datetime.now(timezone.utc) - timedelta(minutes=5)
        test_db.add(DrawExclusion(draw_id=draw.id, participant_a_id=people[1].id, participant_b_id=people[2].id))
        test_db.commit()

        blocked, not_run, runs, emails = [], [], [], []
        monkeypatch.setattr("app.tasks.draw.SessionLocal", lambda: test_db)
        monkeypatch.setattr(test_db, "close", lambda: None)
        monkeypatch.setattr("app.tasks.push_tasks.send_draw_blocked_push_task.delay", lambda *a: blocked.append(a))
        monkeypatch.setattr("app.tasks.push_tasks.send_draw_not_run_push_task.delay", lambda *a: not_run.append(a))
        monkeypatch.setattr("app.tasks.email_tasks.send_draw_not_run_email_task.delay", lambda *a: emails.append(a))
        monkeypatch.setattr("app.tasks.draw.process_draw.delay", lambda *a: runs.append(a))

        result = draw_tasks.execute_scheduled_draw_task.run()
        assert result["skipped_draws"][0]["reason"] == "exclusions_impossible"
        assert blocked == [(draw.id,)] and not not_run and not emails and not runs
        assert test_db.get(Draw, draw.id).status == DrawStatus.ACTIVE.value
