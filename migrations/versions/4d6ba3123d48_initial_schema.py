"""initial schema

Revision ID: 4d6ba3123d48
Revises: 
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = '4d6ba3123d48'
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table('places',
    sa.Column('place_id', sa.Text(), nullable=False),
    sa.Column('name', sa.Text(), nullable=False),
    sa.Column('address', sa.Text(), nullable=True),
    sa.Column('phone_e164', sa.Text(), nullable=True),
    sa.Column('rating', sa.Float(), nullable=True),
    sa.Column('rating_count', sa.Integer(), nullable=True),
    sa.Column('price_level', sa.Text(), nullable=True),
    sa.Column('price_min', sa.Integer(), nullable=True),
    sa.Column('price_max', sa.Integer(), nullable=True),
    sa.Column('hours', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('utc_offset_min', sa.Integer(), nullable=True),
    sa.Column('maps_url', sa.Text(), nullable=True),
    sa.Column('fetched_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.PrimaryKeyConstraint('place_id')
    )
    op.create_table('translations',
    sa.Column('key', sa.Text(), nullable=False),
    sa.Column('lang', sa.Text(), nullable=False),
    sa.Column('script', sa.Text(), nullable=False),
    sa.Column('text', sa.Text(), nullable=False),
    sa.PrimaryKeyConstraint('key', 'lang', 'script')
    )
    op.create_table('users',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=True), nullable=False),
    sa.Column('tg_user_id', sa.BigInteger(), nullable=False),
    sa.Column('tg_chat_id', sa.BigInteger(), nullable=False),
    sa.Column('first_name', sa.Text(), nullable=True),
    sa.Column('lang', sa.Text(), server_default='en-IN', nullable=False),
    sa.Column('script', sa.Text(), server_default='Latn', nullable=False),
    sa.Column('area', sa.Text(), nullable=True),
    sa.Column('plan_time', sa.Time(), server_default='08:00', nullable=False),
    sa.Column('plan_enabled', sa.Boolean(), server_default=sa.text('true'), nullable=False),
    sa.Column('last_plan_date', sa.Date(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('tg_user_id')
    )
    op.create_table('bookings',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=True), nullable=False),
    sa.Column('user_id', sa.BigInteger(), nullable=False),
    sa.Column('place_id', sa.Text(), nullable=False),
    sa.Column('party_size', sa.Integer(), nullable=False),
    sa.Column('local_date', sa.Date(), nullable=False),
    sa.Column('time', sa.Time(), nullable=False),
    sa.Column('fallback_time', sa.Time(), nullable=True),
    sa.Column('customer_name', sa.Text(), nullable=False),
    sa.Column('note', sa.Text(), nullable=True),
    sa.Column('state', sa.Text(), server_default='proposed', nullable=False),
    sa.Column('state_reason', sa.Text(), nullable=True),
    sa.Column('approval_msg_id', sa.BigInteger(), nullable=True),
    sa.Column('proposed_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('approved_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('approved_via', sa.Text(), nullable=True),
    sa.Column('approval_p', sa.Float(), nullable=True),
    sa.Column('call_token', sa.Text(), nullable=True),
    sa.Column('attempt_id', sa.Text(), nullable=True),
    sa.Column('dialled_number', sa.Text(), nullable=True),
    sa.Column('call_started_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('call_status', sa.Text(), nullable=True),
    sa.Column('call_duration_s', sa.Float(), nullable=True),
    sa.Column('interaction_id', sa.Text(), nullable=True),
    sa.Column('agent_outcome', sa.Text(), nullable=True),
    sa.Column('agent_time', sa.Text(), nullable=True),
    sa.Column('prism_confirmed_p', sa.Float(), nullable=True),
    sa.Column('prism_time_p', sa.Float(), nullable=True),
    sa.Column('result_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('plan_item_id', sa.BigInteger(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("state IN ('proposed', 'approved', 'calling', 'confirmed', 'declined', 'unclear', 'not_reached', 'not_called', 'cancelled', 'expired')", name='booking_state'),
    sa.CheckConstraint('party_size BETWEEN 1 AND 20', name='party_size_range'),
    sa.ForeignKeyConstraint(['place_id'], ['places.place_id'], ),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('attempt_id'),
    sa.UniqueConstraint('call_token')
    )
    op.create_index('bookings_user_state', 'bookings', ['user_id', 'state'], unique=False)
    op.create_table('events',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=True), nullable=False),
    sa.Column('user_id', sa.BigInteger(), nullable=True),
    sa.Column('source_id', sa.Text(), nullable=False),
    sa.Column('kind', sa.Text(), nullable=False),
    sa.Column('payload', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('status', sa.Text(), server_default='pending', nullable=False),
    sa.Column('attempts', sa.Integer(), server_default='0', nullable=False),
    sa.Column('run_after', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('locked_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('last_error', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('done_at', sa.DateTime(timezone=True), nullable=True),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('source_id')
    )
    op.create_index('events_ready', 'events', ['run_after', 'id'], unique=False, postgresql_where=sa.text("status = 'pending'"))
    op.create_index('events_running_user', 'events', ['user_id'], unique=False, postgresql_where=sa.text("status = 'running'"))
    op.create_table('planner_sessions',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=True), nullable=False),
    sa.Column('user_id', sa.BigInteger(), nullable=False),
    sa.Column('local_date', sa.Date(), nullable=False),
    sa.Column('sarvam_session_id', sa.Text(), nullable=False),
    sa.Column('agent_version', sa.Integer(), nullable=True),
    sa.Column('clarify_request_id', sa.Text(), nullable=True),
    sa.Column('clarify_questions', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('sarvam_session_id'),
    sa.UniqueConstraint('user_id', 'local_date')
    )
    op.create_table('searches',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=True), nullable=False),
    sa.Column('user_id', sa.BigInteger(), nullable=False),
    sa.Column('query', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('place_ids', postgresql.ARRAY(sa.Text()), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_table('usage_daily',
    sa.Column('user_id', sa.BigInteger(), nullable=False),
    sa.Column('day', sa.Date(), nullable=False),
    sa.Column('kind', sa.Text(), nullable=False),
    sa.Column('count', sa.Integer(), server_default='0', nullable=False),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('user_id', 'day', 'kind')
    )
    op.create_table('plan_items',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=True), nullable=False),
    sa.Column('user_id', sa.BigInteger(), nullable=False),
    sa.Column('title', sa.Text(), nullable=False),
    sa.Column('kind', sa.Text(), server_default='other', nullable=False),
    sa.Column('starts_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('ends_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('place_id', sa.Text(), nullable=True),
    sa.Column('place_name', sa.Text(), nullable=True),
    sa.Column('status', sa.Text(), server_default='planned', nullable=False),
    sa.Column('booking_id', sa.BigInteger(), nullable=True),
    sa.Column('source', sa.Text(), server_default='planner', nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['booking_id'], ['bookings.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['place_id'], ['places.place_id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('plan_items_user_time', 'plan_items', ['user_id', 'starts_at'], unique=False)
    # bookings and plan_items point at each other, so this key is added once both exist.
    op.create_foreign_key('bookings_plan_item_id_fkey', 'bookings', 'plan_items', ['plan_item_id'], ['id'],
                          ondelete='SET NULL')


def downgrade() -> None:
    op.drop_constraint('bookings_plan_item_id_fkey', 'bookings', type_='foreignkey')
    op.drop_index('plan_items_user_time', table_name='plan_items')
    op.drop_table('plan_items')
    op.drop_table('usage_daily')
    op.drop_table('searches')
    op.drop_table('planner_sessions')
    op.drop_index('events_running_user', table_name='events', postgresql_where=sa.text("status = 'running'"))
    op.drop_index('events_ready', table_name='events', postgresql_where=sa.text("status = 'pending'"))
    op.drop_table('events')
    op.drop_index('bookings_user_state', table_name='bookings')
    op.drop_table('bookings')
    op.drop_table('users')
    op.drop_table('translations')
    op.drop_table('places')
