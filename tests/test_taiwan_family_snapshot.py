import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from scripts.export_taiwan_family_snapshot import SOURCES, OUTPUT, export_snapshot


@pytest.fixture
def root(tmp_path):
    repo = Path(__file__).resolve().parents[1]
    for relative in SOURCES.values():
        dest = tmp_path / relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(repo / relative, dest)
    return tmp_path


def change(root, source, mutate):
    path = root / SOURCES[source]
    obj = json.loads(path.read_text())
    mutate(obj)
    path.write_text(json.dumps(obj))


def test_projection_is_lossless_readonly_and_deterministic(root):
    change(root, 'context', lambda c: [row.update({
        'lynch_research': {'policy': {'ranking_effect': 'NONE'}}
    }) for row in c['top5']])
    before = {p: hashlib.sha256((root / p).read_bytes()).hexdigest() for p in SOURCES.values()}
    result = export_snapshot(root)
    ctx = json.loads((root / SOURCES['context']).read_text())
    screen = json.loads((root / SOURCES['screen']).read_text())
    assert result['market_pressure'] == ctx['market_pressure']
    assert [r['symbol'] for r in result['top5']] == [r['symbol'] for r in screen['top5']]
    assert all('lynch_research' in row for row in result['top5'])
    assert all(row['lynch_research']['policy']['ranking_effect'] == 'NONE'
               for row in result['top5'])
    first = (root / OUTPUT).read_bytes()
    export_snapshot(root)
    assert (root / OUTPUT).read_bytes() == first
    assert before == {p: hashlib.sha256((root / p).read_bytes()).hexdigest() for p in SOURCES.values()}
    assert 'master_prompt' not in result


def test_mismatch_does_not_replace_last_valid_snapshot(root):
    export_snapshot(root)
    before = (root / OUTPUT).read_bytes()
    change(root, 'context', lambda c: c['top5'].reverse())
    with pytest.raises(ValueError, match='mismatch'):
        export_snapshot(root)
    assert (root / OUTPUT).read_bytes() == before


def test_duplicate_cta_rejected(root):
    change(root, 'cta', lambda c: c['results'].append(c['results'][0]))
    with pytest.raises(ValueError, match='Duplicate'):
        export_snapshot(root)


def test_check_detects_source_change(root):
    export_snapshot(root)
    change(root, 'context', lambda c: c['market_pressure'].update(reason=['new_formal_reason']))
    with pytest.raises(ValueError, match='does not match'):
        export_snapshot(root, check=True)


def test_metadata_only_refresh_keeps_exact_snapshot_and_original_provenance(root):
    original = export_snapshot(root)
    before = (root / OUTPUT).read_bytes()
    for source in ('dashboard', 'cta', 'context'):
        change(root, source, lambda obj: obj.update(generated_at='2099-01-01T00:00:00Z'))
    change(root, 'context', lambda obj: obj['market_pressure_inputs'].update(
        generated_at='2099-01-01T00:00:00Z'))
    assert export_snapshot(root, check=True) == original
    assert export_snapshot(root) == original
    assert (root / OUTPUT).read_bytes() == before


@pytest.mark.parametrize('field,value', [
    ('reason', ['revised_formal_evidence']),
    ('status', 'STALE_LAST_KNOWN'),
    ('as_of', '2026-01-01'),
    ('light', 'UNKNOWN'),
    ('action', 'PAUSE_NEW_EXPOSURE_REVISED'),
])
def test_formal_pressure_changes_require_new_snapshot(root, field, value):
    export_snapshot(root)
    before = (root / OUTPUT).read_bytes()
    change(root, 'context', lambda obj: obj['market_pressure'].update({field: value}))
    with pytest.raises(ValueError, match='does not match'):
        export_snapshot(root, check=True)
    export_snapshot(root)
    assert (root / OUTPUT).read_bytes() != before


@pytest.mark.parametrize('field', ['score', 'pe', 'pb', 'price_as_of'])
def test_stock_facts_cannot_be_hidden_as_metadata(root, field):
    export_snapshot(root)
    before = (root / OUTPUT).read_bytes()
    value = '2026-01-01' if field == 'price_as_of' else 123.45
    for source in ('screen', 'context'):
        change(root, source, lambda obj: obj['top5'][0].update({field: value}))
    with pytest.raises(ValueError, match='does not match'):
        export_snapshot(root, check=True)
    export_snapshot(root)
    assert (root / OUTPUT).read_bytes() != before


def test_input_verification_changes_require_new_snapshot(root):
    export_snapshot(root)
    change(root, 'context', lambda obj: obj['market_pressure_inputs'].update(status='FETCH_FAILED'))
    with pytest.raises(ValueError, match='does not match'):
        export_snapshot(root, check=True)


@pytest.mark.parametrize('field,values', [('cta', ('WATCH', 'BUY')), ('update_status', ('UNKNOWN', 'CURRENT'))])
def test_cta_changes_require_new_snapshot(root, field, values):
    original = export_snapshot(root)
    symbol = original['top5'][0]['symbol']
    current = original['top5'][0]['individual_cta'][field]
    value = next(candidate for candidate in values if candidate != current)

    def update_cache(obj):
        next(row for row in obj['results'] if row['symbol'] == symbol)[field] = value
    change(root, 'cta', update_cache)
    change(root, 'context', lambda obj: obj['top5'][0]['individual_cta'].update({field: value}))
    with pytest.raises(ValueError, match='does not match'):
        export_snapshot(root, check=True)
    assert export_snapshot(root)['top5'][0]['individual_cta'][field] == value


def test_official_input_value_revision_requires_new_snapshot(root):
    export_snapshot(root)
    change(root, 'context', lambda obj: obj['market_pressure_inputs']['sources']['volatility'].update(value=99))
    with pytest.raises(ValueError, match='does not match'):
        export_snapshot(root, check=True)


def test_rank_change_requires_new_snapshot(root):
    original = export_snapshot(root)
    for source in ('screen', 'context'):
        change(root, source, lambda obj: obj['top5'].reverse())
    with pytest.raises(ValueError, match='does not match'):
        export_snapshot(root, check=True)
    assert export_snapshot(root)['top5'][0]['symbol'] == original['top5'][-1]['symbol']


def test_pressure_persistence_to_public_snapshot_end_to_end(root):
    repo = Path(__file__).resolve().parents[1]
    payload = {
        'as_of': '2026-09-04', 'status': 'CURRENT', 'light': 'RED',
        'reason': ['test_formal_result'], 'confirmed_inputs': {}, 'input_data_as_of': {},
    }
    from scripts.persist_taiwan_market_pressure import persist
    persist(root, payload)
    result = export_snapshot(root)
    assert result['market_pressure']['reason'] == ['test_formal_result']
    assert result['market_pressure']['action'] == 'PAUSE_NEW_EXPOSURE'
    export_snapshot(root, check=True)


def test_final_delivery_blocks_noncurrent_asia_cta(root):
    def mark_country_rows(dashboard):
        for row in dashboard['results']:
            if row.get('symbol') in {'1306', '069500'}:
                row['update_status'] = (
                    'STALE_LAST_KNOWN'
                    if row['symbol'] == '1306' else 'CURRENT'
                )

    change(root, 'dashboard', mark_country_rows)
    result = export_snapshot(root)

    assert result['asia_cta_readiness']['status'] == 'UPDATE_INCOMPLETE'
    assert result['final_delivery_readiness']['status'] == 'UPDATE_INCOMPLETE'
    assert 'ASIA_CTA_1306_NOT_CURRENT' in result['final_delivery_readiness']['issues']


def test_final_delivery_accepts_current_asia_cta(root):
    def mark_country_rows(dashboard):
        for row in dashboard['results']:
            if row.get('symbol') in {'1306', '069500'}:
                row['update_status'] = 'CURRENT'

    change(root, 'dashboard', mark_country_rows)
    result = export_snapshot(root)

    assert result['asia_cta_readiness']['status'] == 'READY'
    assert not any(issue.startswith('ASIA_CTA_')
                   for issue in result['final_delivery_readiness']['issues'])
