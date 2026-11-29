"""已有短码的历史迁移与线上查找必须使用相同身份配置。"""
import pytest


@pytest.mark.parametrize('pepper', ['', '  synthetic-deployment-pepper  '])
def test_legacy_pair_hashes_match_the_running_app_and_keep_existing_values(monkeypatch, tmp_path, pepper):
    from core.app import create_app
    from core.db_models import Pair, PairLink, User
    from core.extensions import db
    from core.security import hash_short_code

    monkeypatch.setenv('PAIR_TOKEN_PEPPER', pepper)
    monkeypatch.setenv('DATABASE_URI', f"sqlite:///{tmp_path / 'legacy-codes.db'}")
    app = create_app()
    with app.app_context():
        db.create_all()
        owner = User(username='legacy-owner', password_hash='unused')
        db.session.add(owner)
        db.session.flush()
        for code, existing in [('31415001', None), ('31415002', 'preserved')]:
            db.session.add(Pair(caregiver_id=owner.id, elder_code='elder-' + code,
                                short_code=code, short_code_hash=existing, community_code='合成社区'))
            db.session.add(PairLink(caregiver_id=owner.id, short_code=code, short_code_hash=existing,
                                    token_hash='synthetic-token', community_code='合成社区'))
        db.session.commit()
    result = app.test_cli_runner().invoke(args=['init-db'])
    assert result.exit_code == 0, result.exception
    with app.app_context():
        for model in (Pair, PairLink):
            assert model.query.filter_by(short_code_hash=hash_short_code('31415001')).one().short_code == '31415001'
            assert model.query.filter_by(short_code='31415002').one().short_code_hash == 'preserved'


def test_explicit_alembic_bind_uses_normalized_deployment_pepper(monkeypatch):
    import hashlib
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine

    monkeypatch.setenv('PAIR_TOKEN_PEPPER', '  synthetic  ')
    root = Path(__file__).resolve().parents[1]
    config = Config(str(root / 'alembic.ini'))
    config.set_main_option('script_location', str(root / 'migrations'))
    engine = create_engine('sqlite://')
    try:
        with engine.begin() as connection:
            config.attributes['connection'] = connection
            connection.exec_driver_sql('CREATE TABLE pairs (id INTEGER PRIMARY KEY, short_code TEXT)')
            connection.exec_driver_sql("INSERT INTO pairs VALUES (1, '31415009')")
            command.stamp(config, '0006_cooling_resource_fields')
            command.upgrade(config, '0007_short_code_hash')
            actual = connection.exec_driver_sql('SELECT short_code_hash FROM pairs').scalar_one()
            assert actual == hashlib.sha256(b'31415009synthetic').hexdigest()
    finally:
        engine.dispose()
