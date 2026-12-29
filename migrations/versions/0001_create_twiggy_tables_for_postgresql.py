"""Create Twiggy tables for a fresh PostgreSQL database."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = '0001'
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'users',
        sa.Column('id', sa.Text(), nullable=False),
        sa.Column('name', sa.Text(), nullable=False),
        sa.Column('email', sa.Text(), nullable=True),
        sa.Column('password_hash', sa.Text(), nullable=True),
        sa.Column('profile', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('kind', sa.Text(), nullable=False),
        sa.CheckConstraint("kind IN ('account', 'eval', 'demo')", name='ck_users_kind'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('email', name='uq_users_email')
    )
    op.create_table(
        'carts',
        sa.Column('user_id', sa.Text(), nullable=False),
        sa.Column('revision', sa.Integer(), server_default='0', nullable=False),
        sa.Column('guards', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('user_id')
    )
    op.create_table(
        'confirmations',
        sa.Column('id', sa.Text(), nullable=False),
        sa.Column('user_id', sa.Text(), nullable=False),
        sa.Column('cart_revision', sa.Integer(), nullable=False),
        sa.Column('stage', sa.Integer(), nullable=False),
        sa.Column('expires_at', sa.BigInteger(), nullable=False),
        sa.CheckConstraint('stage IN (1, 2)', name='ck_confirmations_stage'),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_confirmations_user_id', 'confirmations', ['user_id'], unique=False)
    op.create_table(
        'genie_sessions',
        sa.Column('user_id', sa.Text(), nullable=False),
        sa.Column('state', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.Column('revision', sa.BigInteger(), server_default='0', nullable=False),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('user_id')
    )
    op.create_table(
        'orders',
        sa.Column('id', sa.Text(), nullable=False),
        sa.Column('user_id', sa.Text(), nullable=False),
        sa.Column('sequence', sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column('snapshot', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('placed_at', sa.BigInteger(), nullable=False),
        sa.Column('cancelled_at', sa.BigInteger(), nullable=True),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id')
    )
    op.create_index(
        'ix_orders_owner_latest', 'orders',
        ['user_id', sa.literal_column('placed_at DESC'), sa.literal_column('sequence DESC')],
    )
    op.create_table(
        'sessions',
        sa.Column('digest', sa.Text(), nullable=False),
        sa.Column('user_id', sa.Text(), nullable=False),
        sa.Column('expires_at', sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('digest')
    )
    op.create_table(
        'cart_items',
        sa.Column('user_id', sa.Text(), nullable=False),
        sa.Column('dish_id', sa.Text(), nullable=False),
        sa.Column('quantity', sa.Integer(), nullable=False),
        sa.Column('position', sa.Integer(), nullable=False),
        sa.CheckConstraint('quantity BETWEEN 1 AND 50', name='ck_cart_items_quantity'),
        sa.ForeignKeyConstraint(['user_id'], ['carts.user_id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('user_id', 'dish_id')
    )


def downgrade():
    op.drop_table('cart_items')
    op.drop_table('sessions')
    op.drop_index('ix_orders_owner_latest', table_name='orders')
    op.drop_table('orders')
    op.drop_table('genie_sessions')
    op.drop_index('ix_confirmations_user_id', table_name='confirmations')
    op.drop_table('confirmations')
    op.drop_table('carts')
    op.drop_table('users')
