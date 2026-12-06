"""Candidate browser windows aggregated from the latest online worker reports."""
from uuid import uuid4

import psycopg

from gateway_fixture import MACHINES, desktop_auth


def provider(name, profile_id='shared', label='Shop', available=True):
    return {'provider': name, 'available': available,
        'profiles': [{'profileId': profile_id, 'name': label}] if available else []}


def desktop(api, providers, machine=MACHINES[0], mode='worker', free=0):
    session = str(uuid4())
    api.public.post('/session/report', json=dict(
        sessionId=session, mode=mode, release='0.1.0', capacity=1, freeSlots=free,
        capabilities=[{'platform': 'tiktok', 'action': 'check'}], providers=providers),
        auth=desktop_auth(machine)).raise_for_status()
    return session


def touch(dsn, session_id, age, *, reported=True):
    """Move one session's last contact (and optionally inventory report) `age` into the past."""
    with psycopg.connect(dsn) as conn:
        if reported:
            conn.execute(
                'UPDATE desktop_session SET last_contact_at = clock_timestamp() - '
                'CAST(%s AS interval), reported_at = clock_timestamp() - '
                'CAST(%s AS interval) WHERE session_id = %s',
                (age, age, session_id),
            )
        else:
            conn.execute(
                'UPDATE desktop_session SET last_contact_at = clock_timestamp() - '
                'CAST(%s AS interval) WHERE session_id = %s',
                (age, session_id),
            )


def windows(api):
    response = api.internal.get('/internal/browser-windows')
    response.raise_for_status()
    return response.json()


def test_dedupe_cross_provider_and_exclusions(gateway, gateway_env):
    older = desktop(gateway, [provider('bitbrowser', label='Old name')], machine=MACHINES[0])
    desktop(gateway, [provider('bitbrowser', label='New name'),
        provider('adspower', label='Shop A')], machine=MACHINES[1])
    # A busy worker keeps reporting its inventory, so it still contributes candidates.
    desktop(gateway, [provider('bitbrowser', 'busy', 'Busy')], machine=MACHINES[2], free=0)
    desktop(gateway, [provider('bitbrowser', 'probe', 'Probe')], machine=MACHINES[3], mode='self-check')
    desktop(gateway, [provider('adspower', 'off', 'Off', available=False)], machine=MACHINES[4])
    expired = desktop(gateway, [provider('adspower', 'stale', 'Stale')], machine=MACHINES[5])
    touch(gateway_env, older, '30 seconds')
    touch(gateway_env, expired, '10 minutes')

    body = windows(gateway)
    assert body['count'] == len(body['windows'])
    assert [(w['provider'], w['profileId'], w['name']) for w in body['windows']] == [
        ('adspower', 'shared', 'Shop A'),
        ('bitbrowser', 'busy', 'Busy'),
        ('bitbrowser', 'shared', 'New name'),
    ]


def test_claim_poll_does_not_overwrite_newer_window_name(gateway):
    older = desktop(gateway, [provider('bitbrowser', label='Original name')], machine=MACHINES[0], free=1)
    desktop(gateway, [provider('bitbrowser', label='Renamed')], machine=MACHINES[1], free=1)

    gateway.public.post('/publish-task/claim', json={'sessionId': older, 'waitSeconds': 0},
        auth=desktop_auth(MACHINES[0])).raise_for_status()

    assert [(w['provider'], w['profileId'], w['name']) for w in windows(gateway)['windows']] == [
        ('bitbrowser', 'shared', 'Renamed'),
    ]

    # Re-reporting inventory updates the window name even after a claim poll.
    gateway.public.post('/session/report', json=dict(
        sessionId=older, mode='worker', release='0.1.0', capacity=1, freeSlots=1,
        capabilities=[{'platform': 'tiktok', 'action': 'check'}],
        providers=[provider('bitbrowser', label='Updated again')]),
        auth=desktop_auth(MACHINES[0])).raise_for_status()

    assert [(w['provider'], w['profileId'], w['name']) for w in windows(gateway)['windows']] == [
        ('bitbrowser', 'shared', 'Updated again'),
    ]


def test_no_online_worker_yields_an_empty_list(gateway):
    assert windows(gateway) == {'count':0, 'windows': []}


def test_empty_report_contributes_nothing(gateway):
    desktop(gateway, [], machine=MACHINES[0])
    assert windows(gateway) == {'count':0, 'windows': []}


def test_online_window_uses_the_release_environment(gateway, gateway_env, monkeypatch):
    session = desktop(gateway, [provider('bitbrowser', 'edge', 'Edge')], machine=MACHINES[0])
    touch(gateway_env, session, '2 seconds')
    assert len(windows(gateway)['windows']) ==1
    monkeypatch.setenv('GATEWAY_RELEASE_ONLINE_SECONDS', '1')
    assert windows(gateway)['windows'] == []
