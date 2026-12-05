"""
元数据库 MySQL 仓储

这一层对应文档里的 Meta Repository，负责接收业务实体并落到 Meta MySQL
Repository 自身只关心“如何写入”，而“哪些写操作要放在同一笔事务里”，由 Service 层统一决定

表 字段 指标和字段指标关系都会先以业务实体流转，再在这里统一转成 ORM 模型
问数链路运行时也会从这里读取元数据，用来把召回到的 id 补齐成完整实体
"""

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.entities.column_info import ColumnInfo
from app.entities.column_metric import ColumnMetric
from app.entities.metric_info import MetricInfo
from app.entities.table_info import TableInfo
from app.models.column_info import ColumnInfoMySQL
from app.models.column_metric import ColumnMetricMySQL
from app.models.metric_info import MetricInfoMySQL
from app.models.table_info import TableInfoMySQL
from app.repositories.mysql.meta.mappers.column_info_mapper import ColumnInfoMapper
from app.repositories.mysql.meta.mappers.column_metric_mapper import ColumnMetricMapper
from app.repositories.mysql.meta.mappers.metric_info_mapper import MetricInfoMapper
from app.repositories.mysql.meta.mappers.table_info_mapper import TableInfoMapper


class MetaMySQLRepository:
    """负责把元数据业务实体持久化到 Meta MySQL"""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def save_table_infos(self, table_infos: list[TableInfo]):
        """批量保存表元数据，已存在的表按主键覆盖更新，保证重复构建不会主键冲突"""
        for table_info in table_infos:
            await self.session.merge(TableInfoMapper.to_model(table_info))

    def save_column_infos(self, column_infos: list[ColumnInfo]):
        """批量保存字段元数据。实体到模型的转换统一通过 Mapper 完成"""
        self.session.add_all(
            [ColumnInfoMapper.to_model(column_info) for column_info in column_infos]
        )

    async def save_metric_infos(self, metric_infos: list[MetricInfo]):
        """批量保存指标元数据，已存在的指标按主键覆盖更新"""
        for metric_info in metric_infos:
            await self.session.merge(MetricInfoMapper.to_model(metric_info))

    def save_column_metrics(self, column_metrics: list[ColumnMetric]):
        """批量保存字段与指标的关联关系"""
        self.session.add_all(
            [
                ColumnMetricMapper.to_model(column_metric)
                for column_metric in column_metrics
            ]
        )

    async def delete_column_infos_by_table_ids(self, table_ids: list[str]):
        """删除指定表下的全部字段元数据，重建这些表前调用，清掉配置里已移除的字段"""
        await self.session.execute(
            delete(ColumnInfoMySQL).where(ColumnInfoMySQL.table_id.in_(table_ids))
        )

    async def delete_column_metrics_by_metric_ids(self, metric_ids: list[str]):
        """删除指定指标的全部字段依赖，重建这些指标前调用，清掉已变更的依赖关系"""
        await self.session.execute(
            delete(ColumnMetricMySQL).where(ColumnMetricMySQL.metric_id.in_(metric_ids))
        )

    async def delete_all(self):
        """清空四张元数据表，用于全量重建"""
        for model in (
            ColumnMetricMySQL,
            MetricInfoMySQL,
            ColumnInfoMySQL,
            TableInfoMySQL,
        ):
            await self.session.execute(delete(model))

    async def get_column_info_by_id(self, id: str) -> ColumnInfo | None:
        """按字段 id 查询字段元数据，供召回信息合并阶段补齐字段上下文"""

        column_info: ColumnInfoMySQL | None = await self.session.get(
            ColumnInfoMySQL, id
        )
        if column_info:
            return ColumnInfoMapper.to_entity(column_info)
        else:
            return None

    async def get_table_info_by_id(self, id: str) -> TableInfo | None:
        """按表 id 查询表元数据，最终组装成提示词里的表结构信息"""

        table_info: TableInfoMySQL | None = await self.session.get(TableInfoMySQL, id)
        if table_info:
            return TableInfoMapper.to_entity(table_info)
        else:
            return None

    async def get_table_roles(self) -> dict[str, str]:
        """查询全部表的角色（fact / dim），关联路径补全时用来区分事实表"""
        result = await self.session.execute(
            select(TableInfoMySQL.id, TableInfoMySQL.role)
        )
        return {table_id: role for table_id, role in result.all()}

    async def get_foreign_key_columns(self) -> list[ColumnInfo]:
        """查询全部填写了 ref 的外键字段，用来构建表之间的关联关系图"""
        stmt = select(ColumnInfoMySQL).where(ColumnInfoMySQL.ref.is_not(None))
        result = await self.session.scalars(stmt)
        return [ColumnInfoMapper.to_entity(model) for model in result.all()]

    async def get_key_columns_by_table_id(self, table_id: str) -> list[ColumnInfo]:
        """查询指定表的主外键字段，避免 Join 关键字段被向量召回漏掉"""

        # 主外键字段用于后续生成 join 条件，不能完全依赖向量召回命中
        # 这里走 ORM 查询而不是裸 SQL：column_info 的 examples / alias 是 JSON 列，
        # 只有带上 ORM 列类型信息，SQLAlchemy 才会把 JSON 字符串反序列化成 list，
        # 和 get_column_info_by_id() 保持一致的返回值形态
        stmt = select(ColumnInfoMySQL).where(
            ColumnInfoMySQL.table_id == table_id,
            ColumnInfoMySQL.role.in_(("primary_key", "foreign_key")),
        )
        result = await self.session.scalars(stmt)
        return [ColumnInfoMapper.to_entity(model) for model in result.all()]

    async def get_column_infos_by_table_id(self, table_id: str) -> list[ColumnInfo]:
        """查询一张表的全部字段（按字段 id 排序，保证每次顺序一致），评测的干预实验用它构造理想上下文"""
        stmt = (
            select(ColumnInfoMySQL)
            .where(ColumnInfoMySQL.table_id == table_id)
            .order_by(ColumnInfoMySQL.id)
        )
        result = await self.session.scalars(stmt)
        return [ColumnInfoMapper.to_entity(model) for model in result.all()]

    async def get_metric_info_by_id(self, id: str) -> MetricInfo | None:
        """按指标 id（即指标名）查询指标元数据"""
        model: MetricInfoMySQL | None = await self.session.get(MetricInfoMySQL, id)
        return MetricInfoMapper.to_entity(model) if model else None
