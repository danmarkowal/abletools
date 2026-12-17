import abc
from typing import Any, Dict, Optional


class PluginPatch(abc.ABC):
    """Base class that all built-in and user-defined patches must inherit from.

    Contextual data contains the following keys:
        - vst2_plugin_name: str
        - vst2_plugin_id: int
        - vst2_plugin_version: str
        - vst2_vst_version: str
        - vst2_program_number: int

        - vst3_plugin_name: str
        - vst3_plugin_id: Tuple[int, int, int, int]
        - vst3_plugin_version: str
        - vst3_vst_version: str

        - plugin_vendor: str
        - is_on: bool
    """

    @property
    @abc.abstractmethod
    def name(self) -> str:
        """The human-readable name of the patch."""
        pass

    @abc.abstractmethod
    def should_apply(self, metadata: Dict[str, Any]) -> bool:
        """Determines whether the patch should be applied based on the provided metadata.

        :param metadata: Contextual data
        """
        pass

    @abc.abstractmethod
    def apply(self, hex_data: str, metadata: Dict[str, Any]) -> str:
        """
        Transforms VST2 hex data into VST3 hex data.

        :param hex_data: The original VST2 plugin data as a hex string.
        :param metadata: Contextual data
        :return: The modified VST3 hex string.
        """
        pass

    def apply_controller(self, hex_data: str, metadata: Dict[str, Any]) -> Optional[str]:
        """
        Makes the VST3 controller state (Live's <ControllerState>) from the VST2 data. The result of apply() is the
        processor state (<ProcessorState>).

        Most plugins keep their whole state in the processor state, so by default the controller state is left empty.
        Plugins whose VST2 version saves both states (e.g. ones built with the VST3 SDK's VST2 wrapper) need this.

        :param hex_data: The original VST2 plugin data as a hex string.
        :param metadata: Contextual data
        :return: The VST3 controller state as a hex string, or None to leave it empty.
        """
        return None
