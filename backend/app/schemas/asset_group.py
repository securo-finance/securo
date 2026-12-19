import uuid
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.category import ICON_MAX_LENGTH
from app.schemas.ordering import ListPosition, OrderedIds


class AssetGroupBase(BaseModel):
    name: str
    icon: str = Field("wallet", max_length=ICON_MAX_LENGTH)
    color: str = "#0EA5E9"
    position: ListPosition = 0


class AssetGroupCreate(AssetGroupBase):
    pass


class AssetGroupUpdate(BaseModel):
    name: Optional[str] = None
    icon: Optional[str] = Field(None, max_length=ICON_MAX_LENGTH)
    color: Optional[str] = None
    position: Optional[ListPosition] = None


class AssetGroupReorder(BaseModel):
    group_ids: OrderedIds


class AssetGroupRead(AssetGroupBase):
    # Read back as stored: a wallet saved with a negative position before the
    # range check still has to list.
    position: int = 0
    id: uuid.UUID
    user_id: uuid.UUID
    source: str = "manual"
    connection_id: Optional[uuid.UUID] = None
    # The originating institution — preserved as context even if the user
    # renames the wallet to something like "Renda Fixa Longo Prazo".
    # Null for manual wallets, a bank/broker name for synced ones.
    institution_name: Optional[str] = None
    # Convenience rollup — filled by the service. Expressed in the group's
    # asset currencies without conversion; the frontend already handles
    # multi-currency totals.
    asset_count: int = 0
    current_value: float = 0.0
    current_value_primary: float = 0.0

    model_config = ConfigDict(from_attributes=True)
