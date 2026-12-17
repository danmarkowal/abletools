from dataclasses import dataclass
from enum import Enum
from typing import Tuple, Union


type Uid = Tuple[int, int, int, int]


class PluginFormat(Enum):
    VST2 = "VST2"
    VST3 = "VST3"
    AU = "AU"

    def __str__(self):
        return self.value


@dataclass
class PluginMetadata:
    id: Union[int, Uid]
    name: str
    vendor: str
    version: str
    vst_version: str
    subcategories: str
