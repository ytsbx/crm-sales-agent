"""共享资料、版本、引用和可撤销的客户链接。"""
from alembic import op

revision = "121dec17a001"
down_revision = "0a121d16c001"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""CREATE TABLE library_categories (
    name VARCHAR(40) NOT NULL,
    id BIGSERIAL NOT NULL,
    PRIMARY KEY (id),
    UNIQUE (name)
)""")
    op.execute("""CREATE TABLE library_managers (
    user_id BIGINT NOT NULL,
    PRIMARY KEY (user_id)
)""")
    op.execute("""CREATE TABLE library_shared (
    title VARCHAR(160) NOT NULL,
    category_id BIGINT NOT NULL,
    version INTEGER NOT NULL,
    deleted_at TIMESTAMP WITH TIME ZONE,
    id BIGSERIAL NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    PRIMARY KEY (id),
    FOREIGN KEY(category_id) REFERENCES library_categories (id)
)""")
    op.execute("""CREATE TABLE library_editions (
    material_id BIGINT NOT NULL,
    version INTEGER NOT NULL,
    file_name VARCHAR(255) NOT NULL,
    object_key VARCHAR(255) NOT NULL,
    mime_type VARCHAR(128) NOT NULL,
    size BIGINT NOT NULL,
    uploaded_by BIGINT NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    id BIGSERIAL NOT NULL,
    PRIMARY KEY (id),
    UNIQUE (material_id, version),
    FOREIGN KEY(material_id) REFERENCES library_shared (id)
)""")
    op.execute("""CREATE TABLE library_bindings (
    material_id BIGINT NOT NULL,
    product_id BIGINT NOT NULL,
    sku_id BIGINT NOT NULL,
    id BIGSERIAL NOT NULL,
    PRIMARY KEY (id),
    UNIQUE (material_id, product_id, sku_id),
    FOREIGN KEY(material_id) REFERENCES library_shared (id)
)""")
    op.execute("""CREATE INDEX ix_library_bindings_product_id ON library_bindings (product_id)""")
    op.execute("""CREATE TABLE library_shares (
    material_id BIGINT NOT NULL,
    token VARCHAR(64) NOT NULL,
    owner_id BIGINT NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    expires_at TIMESTAMP WITH TIME ZONE,
    revoked BOOLEAN NOT NULL,
    visits INTEGER NOT NULL,
    downloads INTEGER NOT NULL,
    id BIGSERIAL NOT NULL,
    PRIMARY KEY (id),
    FOREIGN KEY(material_id) REFERENCES library_shared (id),
    UNIQUE (token)
)""")
    op.execute("""CREATE INDEX ix_library_shares_material_id ON library_shares (material_id)""")
    op.execute("INSERT INTO library_categories (name) VALUES ('安装视频'),('使用说明书'),('检测报告'),('认证证书'),('产品图册'),('产品视频'),('其他')")


def downgrade():
    op.drop_table("library_shares")
    op.drop_table("library_bindings")
    op.drop_table("library_editions")
    op.drop_table("library_shared")
    op.drop_table("library_managers")
    op.drop_table("library_categories")
