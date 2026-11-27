"""Process Flow Editor window with Left Panel, Main NodeGraphQt Canvas, and Right Panel."""

import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from PySide6 import QtCore, QtGui, QtWidgets
from PySide6.QtCore import QEvent, QFileSystemWatcher, QObject, QPoint, QPointF, QRectF, QTimer, QUrl, Qt
from PySide6.QtGui import QAction, QColor, QCursor, QDesktopServices, QKeySequence, QShortcut, QShowEvent
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QCompleter,
    QDialog,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressDialog,
    QProxyStyle,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QStatusBar,
    QStyle,
    QStyleOptionMenuItem,
    QTextEdit,
    QToolBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)
from NodeGraphQt import BaseNode, NodeGraph
from NodeGraphQt.constants import PipeEnum
from NodeGraphQt.qgraphics.node_backdrop import BackdropNodeItem
from NodeGraphQt.qgraphics.pipe import PipeItem
from NodeGraphQt.qgraphics.port import PortItem

from reporting_app.controllers.app_controller import AppController
from reporting_app.controllers.flow_controller import ProcessFlowController
from reporting_app.core.bigquery_client_manager import (
    BigQueryConnectionStatus,
    get_bigquery_connection_status,
    invalidate_bigquery_clients,
    prewarm_bigquery_async,
    reconnect_bigquery_async,
    register_connection_status_listener,
    unregister_connection_status_listener,
)
from reporting_app.core.bigquery_run import (
    dry_run_bigquery_sql,
    run_bigquery_import_csv,
    run_bigquery_import_file,
    run_bigquery_script,
    substitute_parameters,
)
from reporting_app.core.models import ProcessFlowInfo, QueryInfo, QueryParameter, Report
from reporting_app.core.result_preview_cache import (
    ResultPreviewCache,
    ResultPreviewData,
    make_bq_cache_key,
    make_csv_cache_key,
    make_file_cache_key,
    normalize_bq_table_ref,
)
from reporting_app.core.sql_parser import sync_query_csv_comments, update_query_csv_comment
from reporting_app.presentation.flow_editor.graph_builder import ProcessFlowGraphBuilder
from reporting_app.utils.date_calc import calculate_import_file_date, format_filename_with_date
try:
    from reporting_app.presentation.flow_editor.nodes import (
        CircularInfoButtonItem,
        CustomNodeTextItem,
        DEFAULT_GROUP_COLOR,
        EXEC_NODE_BASE_FONT_PT,
        EXEC_NODE_MIN_FONT_PT,
        ExecutableNodeItem,
        FloatingPillItem,
        GROUP_DARK_COLORS,
        GroupBoxNode,
        GroupColorButtonItem,
        GroupPlayButtonItem,
        ImportCsvNode,
        ImportFilesNode,
        NoteBodyTextItem,
        NoteNode,
        NoteNodeItem,
        QueryNode,
        TableBoxNode,
    )
except ImportError:
    from reporting_app.presentation.flow_editor.nodes import (
        CircularInfoButtonItem,
        CustomNodeTextItem,
        DEFAULT_GROUP_COLOR,
        EXEC_NODE_BASE_FONT_PT,
        EXEC_NODE_MIN_FONT_PT,
        ExecutableNodeItem,
        FloatingPillItem,
        GROUP_DARK_COLORS,
        GroupBoxNode,
        GroupColorButtonItem,
        GroupPlayButtonItem,
        ImportCsvNode,
        ImportFilesNode,
        QueryNode,
        TableBoxNode,
    )
    class NoteNode(BaseNode):
        __identifier__ = "reporting.nodes"
        NODE_NAME = "NoteNode"

    class NoteNodeItem(NodeItem):
        pass

    class NoteBodyTextItem(QtWidgets.QGraphicsTextItem):
        pass
from reporting_app.presentation.flow_editor.schema_dialog import SchemaEditorDialog
from reporting_app.presentation.flow_editor.parameter_overlay import CanvasParameterOverlay
from reporting_app.presentation.flow_editor.query_tree_widget import QueryManagementPanel
from reporting_app.presentation.flow_editor.report_tree_widget import (
    AddReportDialog,
    NewProcessFlowDialog,
    ReportFlowTreePanel,
)
from reporting_app.presentation.flow_editor.results_preview_widget import (
    TableBoxPreviewSpec,
    TablePreviewItemSpec,
)
from reporting_app.presentation.flow_editor.sql_editor_panel import SqlEditorPanel
from reporting_app.presentation.query_dialog import QueryRunDialog
from reporting_app.presentation.settings_dialog import SettingsDialog

logger = logging.getLogger(__name__)


from reporting_app.presentation.flow_editor.import_dialog import (
    ImportCsvDialog,
    ImportFilesDialog,
    SelectOutputTablesDialog,
)
from reporting_app.presentation.flow_editor.execution_tab import FlowExecutionTab


class ProcessFlowEditorWindow(QMainWindow):
    """Visual Process Flow Editor and unified main application window built on NodeGraphQt."""

    _bq_status_changed = QtCore.Signal(object)

    def __init__(
        self,
        report: Optional[Report] = None,
        flow_info: Optional[ProcessFlowInfo] = None,
        flow_name: Optional[str] = None,
        app_controller: Optional[AppController] = None,
        controller: Optional[AppController] = None,
        parent: Optional[QWidget] = None,
    ):
        super().__init__(parent)
        self.app_controller = app_controller or controller

        if self.app_controller and not self.app_controller.reports_by_key and report is None:
            self.app_controller.initialize()

        if report is None and self.app_controller:
            report = self.app_controller.active_report

        self._has_active_report: bool = report is not None
        if report is None:
            report = Report(name="No Report Selected", folder_path=Path.cwd())

        if self._has_active_report and flow_info is None and not flow_name:
            if self.app_controller and self.app_controller.active_flow_name:
                flow_name = self.app_controller.active_flow_name
            elif report.process_flows:
                flow_name = report.process_flows[0].name
            else:
                flow_name = "Process Flow 01"
            flow_info = report.get_process_flow(flow_name)
        elif self._has_active_report and flow_info is None and flow_name:
            flow_info = report.get_process_flow(flow_name)
        elif flow_info is not None and not flow_name:
            flow_name = flow_info.name

        self.report = report
        self._switching_flow: bool = False
        self._last_left_width: int = ReportFlowTreePanel.DEFAULT_EXPANDED_WIDTH
        self._last_right_width: int = QueryManagementPanel.DEFAULT_EXPANDED_WIDTH
        self._last_sql_panel_width: int = SqlEditorPanel.DEFAULT_WIDTH
        self._sql_panel_open: bool = False
        if self.app_controller and self.app_controller.repo:
            self._sql_panel_open = self.app_controller.repo.get_setting("flow_editor_sql_panel_open", "0") == "1"
            raw_sql_w = self.app_controller.repo.get_setting(
                "flow_editor_sql_panel_width",
                str(SqlEditorPanel.DEFAULT_WIDTH),
            )
            try:
                self._last_sql_panel_width = max(SqlEditorPanel.MINIMUM_WIDTH, int(raw_sql_w))
            except Exception:
                self._last_sql_panel_width = SqlEditorPanel.DEFAULT_WIDTH
        self._sql_panel_query_name: Optional[str] = None
        self._sql_panel_table_box_id: Optional[str] = None
        self._sql_panel_file_path: Optional[Path] = None
        self._sql_panel_disk_text: str = ""
        self._sql_panel_disk_mtime_ns: Optional[int] = None
        self.result_preview_cache = ResultPreviewCache()
        self._restoring_node_selection: bool = False
        self._prompting_sql_save: bool = False
        self._cancelled_sql_switch_in_event: bool = False
        self._empty_canvas_press_pos: Optional[QPoint] = None
        self._did_pan_canvas: bool = False

        # Controller for this process flow
        repo = self.app_controller.repo if self.app_controller else None
        self.flow_controller = ProcessFlowController(
            report=self.report,
            flow_info=flow_info,
            flow_name=flow_name,
            repo=repo,
            parent=self,
        )

        if self._has_active_report:
            self.setWindowTitle(f"Process Flow - {self.report.name} - {self.flow_controller.flow_name}")
        else:
            self.setWindowTitle("Reporting Front End - Process Flow Editor")
        self.resize(1320, 800)
        self.setAttribute(Qt.WA_DeleteOnClose, True)

        self._node_counter = 0
        self._node_positions: Dict[str, Tuple[float, float]] = self.flow_controller.get_node_positions()
        # Track pending query renames (original_disk_name -> current_working_name)
        self._pending_query_renames: Dict[str, str] = {}
        self.show_full_table_names = self.flow_controller.get_show_full_table_names()

        # Auto-save state and debounce timer
        self._is_dirty: bool = False
        self._suppress_dirty: bool = False
        auto_save_pref = True
        if self.app_controller and self.app_controller.repo:
            saved_as = self.app_controller.repo.get_setting("flow_editor_auto_save", "1")
            auto_save_pref = (saved_as != "0")
        self.auto_save_enabled: bool = auto_save_pref

        self._auto_save_timer = QTimer(self)
        self._auto_save_timer.setSingleShot(True)
        self._auto_save_timer.setInterval(1500)
        self._auto_save_timer.timeout.connect(self._on_auto_save_timeout)

        self._init_graph()
        self._build_ui()
        self._setup_canvas_pan_and_select()
        self._load_initial_graph()
        self._wire_auto_save_signals()

        # Connect file watcher / controller change signals
        if self.app_controller:
            self.app_controller.active_report_changed.connect(self._on_report_updated_from_controller)
            self.app_controller.reports_updated.connect(self._on_controller_reports_updated)
            self.app_controller.process_flows_updated.connect(self._on_controller_flows_updated)
            self.app_controller.queries_updated.connect(self._on_controller_queries_updated)
            self.app_controller.status_changed.connect(self._on_controller_status_changed)
            if hasattr(self.app_controller, "watcher") and self.app_controller.watcher is not None:
                self.app_controller.watcher.file_changed.connect(self._on_watched_file_changed)
            QTimer.singleShot(100, self._check_workbench_dataset)

    def _init_graph(self) -> None:
        """Initialize NodeGraphQt instance and register custom nodes."""
        self.graph = NodeGraph()
        self.graph.register_node(QueryNode)
        self.graph.register_node(TableBoxNode)
        self.graph.register_node(ImportCsvNode)
        self.graph.register_node(GroupBoxNode)
        self.graph.register_node(NoteNode)

        # Wire node double click
        self.graph.node_double_clicked.connect(self._on_node_double_clicked)

        # Safeguard NodeGraphQt's _on_nodes_moved against KeyError if a node view was removed or recreated
        orig_on_nodes_moved = self.graph._on_nodes_moved

        def safe_on_nodes_moved(node_data):
            safe_data = {
                nv: prev_pos for nv, prev_pos in node_data.items()
                if getattr(nv, "id", None) in self.graph._model.nodes
            }
            if safe_data:
                orig_on_nodes_moved(safe_data)

        self.graph._on_nodes_moved = safe_on_nodes_moved
        try:
            self.graph.viewer().moved_nodes.disconnect()
            self.graph.viewer().moved_nodes.connect(safe_on_nodes_moved)
        except Exception:
            pass

        try:
            if self.graph.viewer().scene():
                self.graph.viewer().scene().selectionChanged.connect(self._update_run_button_state)
        except Exception as e:
            logger.debug(f"Could not connect scene selectionChanged: {e}")

        # Handle in-place title editing on the node
        def handle_query_title_change(target_node, new_name):
            if getattr(self, "_is_renaming_query", False):
                return
            if not target_node or not new_name:
                return
            if isinstance(target_node, TableBoxNode) or getattr(target_node, "type_", "") == "reporting.nodes.TableBoxNode":
                return
            is_group = isinstance(target_node, GroupBoxNode) or getattr(target_node, "type_", "") == "reporting.nodes.GroupBoxNode"
            is_note = isinstance(target_node, NoteNode) or getattr(target_node, "type_", "") == "reporting.nodes.NoteNode"
            old_name = target_node.name() if (is_group or is_note) else (target_node.get_property("query_name") or target_node.name())
            new_name = new_name.strip()
            if not new_name or new_name == old_name:
                return
            if isinstance(target_node, QueryNode) or getattr(target_node, "type_", "") == "reporting.nodes.QueryNode":
                self._on_query_renamed(old_name, new_name)
            elif isinstance(target_node, ImportCsvNode) or getattr(target_node, "type_", "") == "reporting.nodes.ImportCsvNode":
                target_node.set_name(new_name)
                self._sync_graph_topology()
            elif is_group:
                target_node.model.name = new_name
                if hasattr(target_node, "view") and target_node.view:
                    target_node.view.name = new_name
                self._mark_dirty_and_schedule_save()
            elif is_note:
                target_node.model.name = new_name
                if hasattr(target_node, "view") and target_node.view:
                    target_node.view.name = new_name
                    if hasattr(target_node.view, "_calc_size_and_draw"):
                        target_node.view._calc_size_and_draw()
                self._node_positions[new_name] = (float(target_node.pos()[0]), float(target_node.pos()[1]))
                self._mark_dirty_and_schedule_save()

        def on_graph_property_changed(node, prop_name, value):
            if prop_name == "name":
                handle_query_title_change(node, str(value))

        def on_viewer_node_name_changed(node_id, new_name):
            target_node = None
            for n in self.graph.all_nodes():
                if n.id == node_id or (hasattr(n, "view") and getattr(n.view, "id", None) == node_id):
                    target_node = n
                    break
            handle_query_title_change(target_node, str(new_name))

        self.graph.property_changed.connect(on_graph_property_changed)
        try:
            self.graph.viewer().node_name_changed.connect(on_viewer_node_name_changed)
        except Exception as e:
            logger.debug(f"Could not connect viewer node_name_changed: {e}")

        # Wire node (i) info button click to open log viewer pre-filtered to that node
        viewer = self.graph.viewer()
        if not hasattr(viewer, "node_info_clicked"):
            class _ViewerSignalEmitter(QtCore.QObject):
                node_info_clicked = QtCore.Signal(str)
            viewer._info_emitter = _ViewerSignalEmitter()
            viewer.node_info_clicked = viewer._info_emitter.node_info_clicked
        viewer.node_info_clicked.connect(lambda node_name: self._on_open_logs(filter_node=node_name))

        # Wire group box (▶) play button click to execute all executable nodes in that group
        if not hasattr(viewer, "group_play_clicked"):
            class _GroupPlaySignalEmitter(QtCore.QObject):
                group_play_clicked = QtCore.Signal(str)
            viewer._group_play_emitter = _GroupPlaySignalEmitter()
            viewer.group_play_clicked = viewer._group_play_emitter.group_play_clicked
        viewer.group_play_clicked.connect(self._on_group_play_clicked)

        # Wire group box color palette change to update GroupBoxNode model and trigger auto-save
        if not hasattr(viewer, "group_color_changed"):
            class _GroupColorSignalEmitter(QtCore.QObject):
                group_color_changed = QtCore.Signal(str, list)
            viewer._group_color_emitter = _GroupColorSignalEmitter()
            viewer.group_color_changed = viewer._group_color_emitter.group_color_changed
        viewer.group_color_changed.connect(self._on_group_color_changed)

        # Wire note text change to update NoteNode model and trigger auto-save
        if not hasattr(viewer, "node_note_text_changed"):
            class _NoteTextSignalEmitter(QtCore.QObject):
                node_note_text_changed = QtCore.Signal(str, str)
            viewer._note_text_emitter = _NoteTextSignalEmitter()
            viewer.node_note_text_changed = viewer._note_text_emitter.node_note_text_changed
        viewer.node_note_text_changed.connect(self._on_note_text_changed)

        # Wire note collapse toggle to update NoteNode model and trigger auto-save
        if not hasattr(viewer, "node_note_collapsed_changed"):
            class _NoteCollapsedSignalEmitter(QtCore.QObject):
                node_note_collapsed_changed = QtCore.Signal(str, bool)
            viewer._note_collapsed_emitter = _NoteCollapsedSignalEmitter()
            viewer.node_note_collapsed_changed = viewer._note_collapsed_emitter.node_note_collapsed_changed
        viewer.node_note_collapsed_changed.connect(self._on_note_collapsed_changed)

    def _setup_canvas_pan_and_select(self) -> None:
        """Configure left-click empty space panning, smooth resize, and Ctrl+drag multi-select on NodeViewer."""
        viewer = self.graph.viewer()
        # SmartViewportUpdate updates only actual dirty rects instead of merging full bounding boxes.
        viewer.setViewportUpdateMode(QtWidgets.QGraphicsView.SmartViewportUpdate)

        orig_mouse_press = viewer.mousePressEvent
        orig_mouse_move = viewer.mouseMoveEvent
        orig_mouse_release = viewer.mouseReleaseEvent
        orig_items_near = viewer._items_near
        orig_update_scene = viewer._update_scene

        viewer._last_zoomed_out_lod = None

        def _sync_zoom_lod_pills() -> None:
            """Update FloatingPillItem visibility only when zoom crosses the LOD threshold."""
            scale = float(viewer.transform().m11())
            is_zoomed_out = (EXEC_NODE_BASE_FONT_PT * scale) < EXEC_NODE_MIN_FONT_PT
            if viewer._last_zoomed_out_lod == is_zoomed_out:
                return
            viewer._last_zoomed_out_lod = is_zoomed_out
            scene = viewer.scene() if hasattr(viewer, "scene") else None
            if scene is None:
                return
            for scene_item in scene.items():
                if isinstance(scene_item, ExecutableNodeItem):
                    scene_item.sync_pill_visibility(zoomed_out=is_zoomed_out)

        def custom_update_scene() -> None:
            orig_update_scene()
            _sync_zoom_lod_pills()

        viewer._sync_zoom_lod_pills = _sync_zoom_lod_pills
        viewer._update_scene = custom_update_scene

        def custom_items_near(pos, item_type=None, width=20, height=20):
            raw_items = list(orig_items_near(pos, None, width, height))
            try:
                vp_pt = viewer.mapFromScene(pos)
                for vp_itm in viewer.items(vp_pt):
                    if isinstance(vp_itm, FloatingPillItem) and vp_itm not in raw_items:
                        raw_items.insert(0, vp_itm)
            except Exception:
                pass
            resolved = []
            for itm in raw_items:
                target = getattr(itm, "_node_item", None) if isinstance(itm, FloatingPillItem) else itm
                if target is None:
                    continue
                if not item_type or isinstance(target, item_type):
                    if target not in resolved:
                        resolved.append(target)
            return resolved

        viewer._items_near = custom_items_near

        self._in_viewer_resize = False

        def _sync_scene_range_preserving_scale(target_scale: float, center: QtCore.QPointF) -> None:
            """Resize viewer._scene_range so NodeViewer._update_scene() (fitInView) preserves target_scale exactly."""
            if target_scale <= 1e-6:
                return
            vp = viewer.viewport() if hasattr(viewer, "viewport") else None
            if vp is not None and vp.width() > 6 and vp.height() > 6:
                eff_w = float(vp.width() - 4)
                eff_h = float(vp.height() - 4)
            elif viewer.width() > 6 and viewer.height() > 6:
                eff_w = float(viewer.width() - 4)
                eff_h = float(viewer.height() - 4)
            else:
                return

            scene_w = eff_w / target_scale
            scene_h = eff_h / target_scale
            viewer._scene_range = QtCore.QRectF(
                center.x() - (scene_w / 2.0),
                center.y() - (scene_h / 2.0),
                scene_w,
                scene_h,
            )
            viewer._update_scene()

            # Self-correct once for any platform/DPI difference in Qt fitInView's internal margin
            actual_scale = float(viewer.transform().m11())
            if actual_scale > 1e-6 and abs(actual_scale - target_scale) / target_scale > 1e-4:
                factor = actual_scale / target_scale
                scene_w *= factor
                scene_h *= factor
                viewer._scene_range = QtCore.QRectF(
                    center.x() - (scene_w / 2.0),
                    center.y() - (scene_h / 2.0),
                    scene_w,
                    scene_h,
                )
                viewer._update_scene()

        viewer._sync_scene_range_preserving_scale = _sync_scene_range_preserving_scale

        def custom_viewer_resize(event):
            # Reveal more/less canvas area on resize or side-panel toggle while keeping zoom constant
            # AND updating viewer._scene_range so the next pan/zoom never jumps.
            if self._in_viewer_resize:
                QtWidgets.QGraphicsView.resizeEvent(viewer, event)
                return
            self._in_viewer_resize = True
            try:
                cur_scale = float(viewer.transform().m11())
                old_center = QtCore.QPointF(viewer._scene_range.center())
                viewer._last_size = viewer.size()
                QtWidgets.QGraphicsView.resizeEvent(viewer, event)
                if cur_scale > 1e-6:
                    _sync_scene_range_preserving_scale(cur_scale, old_center)
            finally:
                self._in_viewer_resize = False

        viewer.resizeEvent = custom_viewer_resize

        # Disable default context menu policy on viewer so our custom right click menu takes precedence
        viewer.setContextMenuPolicy(Qt.CustomContextMenu)
        if hasattr(viewer, "viewport") and viewer.viewport():
            viewer.viewport().setContextMenuPolicy(Qt.CustomContextMenu)

        def custom_mouse_press(event):
            if not getattr(self, "_prompting_sql_save", False):
                self._cancelled_sql_switch_in_event = False
            # If user right-clicks while dragging a live connection noodle, cancel the action
            if getattr(viewer, "_LIVE_PIPE", None) and viewer._LIVE_PIPE.isVisible():
                if event.button() in (Qt.RightButton, Qt.LeftButton):
                    viewer.end_live_connection()
                    event.accept()
                    return

            if event.button() == Qt.RightButton:
                map_pos = viewer.mapToScene(event.pos())
                self._show_canvas_context_menu(event.pos(), map_pos)
                event.accept()
                return

            if event.button() == Qt.LeftButton:
                mods = event.modifiers()
                # If Ctrl held: multi-select marquee mode
                if mods & Qt.ControlModifier:
                    viewer.MMB_state = False
                    viewer.SHIFT_state = True
                    viewer.CTRL_state = False
                    return orig_mouse_press(event)

                # Clear any stale mouse grabber left by header control buttons before hit-testing
                scene = viewer.scene()
                if scene is not None:
                    grabber = scene.mouseGrabberItem()
                    if isinstance(grabber, (GroupColorButtonItem, GroupPlayButtonItem)):
                        try:
                            grabber.ungrabMouse()
                        except Exception:
                            pass

                # Check if click lands on or near a pipe item: select only the pipe
                map_pos = viewer.mapToScene(event.pos())
                items_exact = scene.items(map_pos) if scene else []
                vp_items = viewer.items(event.pos())
                pill_clicked = next((it for it in vp_items if isinstance(it, FloatingPillItem)), None)
                if pill_clicked is not None and pill_clicked not in items_exact:
                    items_exact.insert(0, pill_clicked)
                # Check if user clicked directly on a port or UI control button (which have priority over pipes)
                control_clicked = next(
                    (
                        it for it in items_exact
                        if isinstance(
                            it,
                            (
                                PortItem,
                                GroupPlayButtonItem,
                                GroupColorButtonItem,
                                CustomNodeTextItem,
                                CircularInfoButtonItem,
                                NoteBodyTextItem,
                                FloatingPillItem,
                            ),
                        )
                    ),
                    None,
                )
                if isinstance(control_clicked, GroupColorButtonItem):
                    target_group_item = getattr(control_clicked, "_group_item", None) or control_clicked.parentItem()
                    viewer.LMB_state = False
                    if hasattr(event, "globalPosition"):
                        global_pt = event.globalPosition().toPoint()
                    elif hasattr(viewer, "viewport") and viewer.viewport():
                        global_pt = viewer.viewport().mapToGlobal(event.pos())
                    else:
                        global_pt = viewer.mapToGlobal(event.pos())
                    if target_group_item is not None and hasattr(target_group_item, "_on_color_btn_clicked"):
                        target_group_item._on_color_btn_clicked(global_pt)
                    event.accept()
                    return
                if not control_clicked:
                    # Check if click is on or close to a pipe
                    items_near_pipe = viewer._items_near(map_pos, PipeItem, 8, 8)
                    pipe_item = next((it for it in items_exact if isinstance(it, PipeItem)), None)
                    if not pipe_item and items_near_pipe:
                        pipe_item = items_near_pipe[0]
                    if pipe_item:
                        # Deselect other items and select only this pipe
                        self.graph.clear_selection()
                        if viewer.scene():
                            viewer.scene().clearSelection()
                        pipe_item.setSelected(True)
                        event.accept()
                        return

                # Check if click lands on empty canvas (no node / pipe / zoomed-out pill)
                items_near = viewer._items_near(map_pos, None, 15, 15)
                if not items_near and pill_clicked is None:
                    # Defer deselect until mouse release so panning never triggers unsaved-SQL prompt
                    self._empty_canvas_press_pos = QPoint(event.pos())
                    self._did_pan_canvas = False
                    viewer.ALT_state = False
                    viewer.MMB_state = True
                    viewer._origin_pos = event.pos()
                    viewer._previous_pos = event.pos()
                    viewer.viewport().setCursor(Qt.ClosedHandCursor)
                    event.accept()
                    return

            return orig_mouse_press(event)

        def custom_mouse_move(event):
            if viewer.MMB_state and self._empty_canvas_press_pos is not None:
                viewer.ALT_state = False
                if (event.pos() - self._empty_canvas_press_pos).manhattanLength() >= 4:
                    self._did_pan_canvas = True
            return orig_mouse_move(event)

        def custom_mouse_release(event):
            if event.button() == Qt.RightButton:
                event.accept()
                return

            if event.button() == Qt.LeftButton and viewer.MMB_state:
                viewer.MMB_state = False
                viewer.viewport().unsetCursor()
                was_click_only = (
                    self._empty_canvas_press_pos is not None
                    and not self._did_pan_canvas
                )
                self._empty_canvas_press_pos = None
                self._did_pan_canvas = False
                if was_click_only:
                    self._on_deselect_all()
                event.accept()
                return

            return orig_mouse_release(event)

        # Intercept sceneMousePressEvent so dragging never detaches or starts from a pipe
        orig_scene_mouse_press = viewer.sceneMousePressEvent

        def custom_scene_mouse_press(event):
            if event.button() == Qt.LeftButton:
                pos = event.scenePos()
                items = viewer._items_near(pos, None, 5, 5)
                has_port = any(isinstance(it, PortItem) for it in items)
                has_node = any(
                    (hasattr(it, "node") or hasattr(it, "type_")) and not isinstance(it, BackdropNodeItem)
                    for it in items
                    if not isinstance(it, PipeItem)
                )
                pipe_item = next((it for it in items if isinstance(it, PipeItem)), None)
                # If clicking on a pipe and NOT directly on a port or foreground node, do not allow pipe detachment
                if pipe_item and not has_port and not has_node:
                    self.graph.clear_selection()
                    if viewer.scene():
                        viewer.scene().clearSelection()
                    pipe_item.setSelected(True)
                    return
            return orig_scene_mouse_press(event)

        viewer.sceneMousePressEvent = custom_scene_mouse_press
        viewer.mousePressEvent = custom_mouse_press
        viewer.mouseMoveEvent = custom_mouse_move
        viewer.mouseReleaseEvent = custom_mouse_release

        # Color the live dashed noodle according to the connector being dragged
        orig_start_live_connection = viewer.start_live_connection

        def custom_start_live_connection(selected_port):
            # Live connections can ONLY be started from a valid PortItem, NEVER directly from a pipe!
            if not isinstance(selected_port, PortItem):
                return

            # Allow starting a manual connection from run_out, run_in, out_tables, csv_out, in_csv
            port_name = getattr(selected_port, "name", "")
            if port_name not in ("run_out", "run_in", "out_tables", "csv_out", "in_csv"):
                return

            if viewer._origin_pos is None and selected_port:
                viewer._origin_pos = viewer.mapFromScene(selected_port.scenePos())
            orig_start_live_connection(selected_port)
            if selected_port and hasattr(viewer, "_LIVE_PIPE") and viewer._LIVE_PIPE:
                port_color = getattr(selected_port, "color", None)
                if port_color:
                    viewer._LIVE_PIPE.set_pipe_styling(
                        color=port_color,
                        width=3,
                        style=PipeEnum.DRAW_TYPE_DASHED.value,
                    )

        viewer.start_live_connection = custom_start_live_connection

        # Intercept live connection release on empty space or invalid ports
        orig_apply_live_connection = viewer.apply_live_connection

        def custom_apply_live_connection(event):
            start_port = getattr(viewer, "_start_port", None)
            pipe_visible = getattr(viewer, "_LIVE_PIPE", None) and viewer._LIVE_PIPE.isVisible()
            if pipe_visible and start_port is not None:
                start_name = getattr(start_port, "name", "")
                if start_name not in ("run_out", "run_in", "out_tables", "csv_out", "in_csv"):
                    viewer.end_live_connection()
                    return

                # Check if mouse release lands on any existing port
                scene_pos = event.scenePos()
                end_port = None
                for item in viewer.scene().items(scene_pos):
                    if isinstance(item, PortItem):
                        end_port = item
                        break

                if end_port is None:
                    # Connection dropped onto empty canvas space
                    p_name = getattr(start_port, "name", "")
                    p_node_item = getattr(start_port, "node", None)
                    p_base_node = next((n for n in self.graph.all_nodes() if getattr(n, "view", None) == p_node_item), None)
                    viewer.end_live_connection()
                    if p_base_node is not None:
                        self._handle_empty_space_port_drop(p_base_node, p_name, scene_pos.x(), scene_pos.y())
                    return
                else:
                    # Connection dropped onto an existing port:
                    # Enforce that user can ONLY connect compatible ports
                    end_name = getattr(end_port, "name", "")
                    valid_connection = (
                        (start_name == "run_out" and end_name == "run_in")
                        or (start_name == "run_in" and end_name == "run_out")
                        or (start_name == "csv_out" and end_name == "in_csv")
                        or (start_name == "in_csv" and end_name == "csv_out")
                    )
                    if not valid_connection:
                        # Reject disallowed connection
                        viewer.end_live_connection()
                        self.status_bar.showMessage("Manual execution connections are only allowed between compatible ports.", 3000)
                        return

            orig_apply_live_connection(event)

        viewer.apply_live_connection = custom_apply_live_connection

        # Direct Drag & Drop event handling on the viewer and its viewport
        def custom_drag_enter(event):
            mime = event.mimeData()
            if (
                mime.hasFormat("application/x-query-name")
                or (mime.hasText() and mime.text().startswith("query:"))
                or (mime.hasText() and self.report.get_query(mime.text().strip()) is not None)
            ):
                event.acceptProposedAction()
            else:
                event.ignore()

        def custom_drag_move(event):
            mime = event.mimeData()
            if (
                mime.hasFormat("application/x-query-name")
                or (mime.hasText() and mime.text().startswith("query:"))
                or (mime.hasText() and self.report.get_query(mime.text().strip()) is not None)
            ):
                event.acceptProposedAction()
            else:
                event.ignore()

        def custom_drop(event):
            mime = event.mimeData()
            query_name = ""
            if mime.hasFormat("application/x-query-name"):
                query_name = bytes(mime.data("application/x-query-name")).decode("utf-8")
            elif mime.hasText():
                text = mime.text().strip()
                if text.startswith("query:"):
                    query_name = text[len("query:"):].strip()
                elif self.report.get_query(text):
                    query_name = text

            if query_name:
                local_pt = event.position().toPoint() if hasattr(event, "position") else event.pos()
                vp = viewer.viewport() if hasattr(viewer, "viewport") and viewer.viewport() else viewer
                scene_pos = viewer.mapToScene(local_pt)
                self._handle_query_drop(query_name, scene_pos.x(), scene_pos.y())
                event.acceptProposedAction()
            else:
                event.ignore()

        viewer.setAcceptDrops(True)
        viewer.dragEnterEvent = custom_drag_enter
        viewer.dragMoveEvent = custom_drag_move
        viewer.dropEvent = custom_drop

    def _find_executable_node_near(self, scene_pos: QtCore.QPointF) -> Optional[BaseNode]:
        """Find a QueryNode or ImportCsvNode directly under the given scene point."""
        viewer = self.graph.viewer()
        items = viewer.scene().items(scene_pos) if viewer.scene() else []
        for item in items:
            resolved_item = getattr(item, "_node_item", item) if isinstance(item, FloatingPillItem) else item
            # Check if item corresponds to a node view
            for node in self.graph.all_nodes():
                if isinstance(node, (QueryNode, ImportCsvNode)) or getattr(node, "type_", "") in ("reporting.nodes.QueryNode", "reporting.nodes.ImportCsvNode"):
                    if getattr(node, "view", None) in (item, resolved_item) or (hasattr(resolved_item, "topLevelItem") and resolved_item.topLevelItem() == getattr(node, "view", None)):
                        return node
                    # Also check parents
                    cur = resolved_item
                    while cur:
                        if cur == getattr(node, "view", None):
                            return node
                        cur = cur.parentItem() if hasattr(cur, "parentItem") else None
        return None

    def _find_group_node_near(self, scene_pos: QtCore.QPointF) -> Optional[GroupBoxNode]:
        """Find the most specific GroupBoxNode under the given scene point (header hits, smallest area, frontmost)."""
        viewer = self.graph.viewer()
        scene = viewer.scene() if viewer else None
        scene_items = scene.items(scene_pos) if scene else []
        stack_ranks = {item: idx for idx, item in enumerate(scene_items)}
        default_rank = len(scene_items)

        candidates: List[Tuple[int, float, int, GroupBoxNode]] = []
        for node in self.graph.all_nodes():
            if not (isinstance(node, GroupBoxNode) or getattr(node, "type_", "") == "reporting.nodes.GroupBoxNode"):
                continue
            view = getattr(node, "view", None)
            if not view:
                continue
            local_pos = view.mapFromScene(scene_pos)
            rect = view.boundingRect()
            if not rect.contains(local_pos):
                continue
            header_h = float(getattr(view, "HEADER_HEIGHT", 32.0))
            in_header = local_pos.y() <= (rect.top() + header_h + 4.0)
            area = max(1.0, float(rect.width()) * float(rect.height()))
            rank = stack_ranks.get(view, default_rank)
            candidates.append((0 if in_header else 1, area, rank, node))

        if not candidates:
            return None
        candidates.sort(key=lambda entry: (entry[0], entry[1], entry[2]))
        return candidates[0][3]

    def _find_note_node_near(self, scene_pos: QtCore.QPointF) -> Optional[NoteNode]:
        """Find a NoteNode directly under the given scene point."""
        viewer = self.graph.viewer()
        items = viewer.scene().items(scene_pos) if viewer.scene() else []
        for item in items:
            for node in self.graph.all_nodes():
                if isinstance(node, NoteNode) or getattr(node, "type_", "") == "reporting.nodes.NoteNode":
                    if getattr(node, "view", None) == item:
                        return node
                    cur = item
                    while cur:
                        if cur == getattr(node, "view", None):
                            return node
                        cur = cur.parentItem() if hasattr(cur, "parentItem") else None
        return None

    @staticmethod
    def _create_color_swatch_icon(r: int, g: int, b: int, selected: bool = False) -> QtGui.QIcon:
        """Create a circular swatch QIcon for a dark-mode group color."""
        pix = QtGui.QPixmap(18, 18)
        pix.fill(QtCore.Qt.transparent)
        p = QtGui.QPainter(pix)
        p.setRenderHint(QtGui.QPainter.Antialiasing, True)
        p.setBrush(QtGui.QBrush(QtGui.QColor(r, g, b)))
        if selected:
            p.setPen(QtGui.QPen(QtGui.QColor(245, 245, 250), 2.0))
        else:
            p.setPen(QtGui.QPen(QtGui.QColor(135, 138, 152, 190), 1.2))
        p.drawEllipse(QtCore.QRectF(2.0, 2.0, 14.0, 14.0))
        p.end()
        return QtGui.QIcon(pix)

    @staticmethod
    def _create_group_toolbar_icon() -> QtGui.QIcon:
        """Create a crisp custom group-box icon for the top bar button."""
        pix = QtGui.QPixmap(20, 20)
        pix.fill(QtCore.Qt.transparent)
        p = QtGui.QPainter(pix)
        p.setRenderHint(QtGui.QPainter.Antialiasing, True)

        # Group box body & header bar
        box_rect = QtCore.QRectF(1.5, 2.5, 15.0, 14.0)
        p.setPen(QtGui.QPen(QtGui.QColor(150, 155, 215), 1.4))
        p.setBrush(QtGui.QBrush(QtGui.QColor(54, 54, 86, 175)))
        p.drawRoundedRect(box_rect, 2.5, 2.5)

        header_rect = QtCore.QRectF(1.5, 2.5, 15.0, 4.5)
        p.setPen(QtCore.Qt.NoPen)
        p.setBrush(QtGui.QBrush(QtGui.QColor(86, 86, 135, 235)))
        p.drawRoundedRect(header_rect, 2.0, 2.0)

        # Mini inner nodes
        p.setBrush(QtGui.QBrush(QtGui.QColor(210, 215, 235, 220)))
        p.drawRoundedRect(QtCore.QRectF(3.5, 9.2, 4.5, 4.5), 1.0, 1.0)
        p.drawRoundedRect(QtCore.QRectF(9.8, 9.2, 4.5, 4.5), 1.0, 1.0)

        # Plus badge at bottom-right
        badge_rect = QtCore.QRectF(11.5, 11.5, 7.5, 7.5)
        p.setPen(QtGui.QPen(QtGui.QColor(35, 38, 46), 1.0))
        p.setBrush(QtGui.QBrush(QtGui.QColor(72, 168, 104)))
        p.drawEllipse(badge_rect)

        p.setPen(QtGui.QPen(QtGui.QColor(255, 255, 255), 1.5, QtCore.Qt.SolidLine, QtCore.Qt.RoundCap))
        cx, cy = badge_rect.center().x(), badge_rect.center().y()
        p.drawLine(QtCore.QPointF(cx - 2.0, cy), QtCore.QPointF(cx + 2.0, cy))
        p.drawLine(QtCore.QPointF(cx, cy - 2.0), QtCore.QPointF(cx, cy + 2.0))

        p.end()
        return QtGui.QIcon(pix)

    def _get_selected_pipes(self) -> List[PipeItem]:
        """Return list of currently selected PipeItems in the scene."""
        scene = self.graph.viewer().scene()
        if not scene:
            return []
        return [item for item in scene.selectedItems() if isinstance(item, PipeItem)]

    def _delete_selected_blue_pipes(self) -> None:
        """Delete selected blue execution connections (run_out -> run_in) to remove links."""
        pipes = self._get_selected_pipes()
        deleted_count = 0
        for pipe in pipes:
            out_p = getattr(pipe, "output_port", None)
            in_p = getattr(pipe, "input_port", None)
            if not out_p or not in_p:
                continue
            # Blue noodles connect run_out to run_in between executable nodes
            if out_p.name == "run_out" and in_p.name == "run_in":
                # Disconnect ports in NodeGraphQt model
                out_base_node = next((n for n in self.graph.all_nodes() if getattr(n, "view", None) == out_p.node), None)
                in_base_node = next((n for n in self.graph.all_nodes() if getattr(n, "view", None) == in_p.node), None)
                if out_base_node and in_base_node:
                    src_port = out_base_node.get_output("run_out")
                    tgt_port = in_base_node.get_input("run_in")
                    if src_port and tgt_port:
                        try:
                            src_port.disconnect_from(tgt_port)
                            deleted_count += 1
                        except Exception as e:
                            logger.debug(f"Could not disconnect {src_port} from {tgt_port}: {e}")
                # Remove pipe graphics item from scene
                try:
                    pipe.disconnect()
                except Exception:
                    pass
                try:
                    if pipe.scene():
                        pipe.scene().removeItem(pipe)
                except Exception:
                    pass

        if deleted_count > 0:
            self._on_save(show_popup=False)
            self.status_bar.showMessage(f"Deleted {deleted_count} connection(s).", 3000)
        else:
            self.status_bar.showMessage("Only blue execution connections can be deleted.", 3000)

    def _show_canvas_context_menu(self, viewport_pos: QPoint, scene_pos: QtCore.QPointF) -> None:
        """Display context menu on canvas right-click with tabulated shortcut keys."""
        viewer = self.graph.viewer()
        target_node = self._find_executable_node_near(scene_pos)
        target_group = self._find_group_node_near(scene_pos) if not target_node else None
        target_note = self._find_note_node_near(scene_pos) if not target_node else None
        selected_nodes = self._get_selected_query_nodes()
        selected_pipes = self._get_selected_pipes()

        # If only connecting noodles are selected, show only 'Delete connection(s)'
        if selected_pipes and not selected_nodes and not self.graph.selected_nodes():
            menu = QMenu(self)
            del_action = menu.addAction("Delete connection(s)")
            del_action.setShortcut(QKeySequence("Delete"))
            del_action.setShortcutVisibleInContextMenu(True)
            del_action.triggered.connect(self._delete_selected_blue_pipes)
            global_pt = viewer.viewport().mapToGlobal(viewport_pos) if hasattr(viewer, "viewport") and viewer.viewport() else viewer.mapToGlobal(viewport_pos)
            menu.exec(global_pt)
            return

        menu = QMenu(self)

        def add_menu_item(label: str, shortcut: str, callback) -> QAction:
            action = menu.addAction(label)
            if shortcut:
                action.setShortcut(QKeySequence(shortcut))
                action.setShortcutVisibleInContextMenu(True)
            action.triggered.connect(callback)
            return action

        if target_node:
            # Right-clicking on a query/import CSV node selects it
            if target_node not in selected_nodes:
                self.graph.clear_selection()
                target_node.set_selected(True)
                selected_nodes = [target_node]
                self._update_run_button_state()

            # Query node context menu items
            add_menu_item("Run Selected Queries", "F5", self.run_selected_queries)
            run_from_act = menu.addAction("Run From Query")
            run_from_act.triggered.connect(lambda: self.run_from_query(target_node))
            add_menu_item("Edit Query", "e", lambda: self._on_node_double_clicked(target_node))
            menu.addSeparator()
            node_name = target_node.get_property("query_name") or target_node.name()
            open_log_act = menu.addAction("Open Log")
            open_log_act.triggered.connect(lambda: self._on_open_logs(filter_node=node_name))

        else:
            if target_note is not None:
                if target_note not in self.graph.selected_nodes():
                    self.graph.clear_selection()
                    target_note.set_selected(True)
                    self._update_run_button_state()

                add_menu_item(
                    "Edit Note",
                    "e",
                    lambda: target_note.view.start_note_editing()
                    if hasattr(target_note, "view") and hasattr(target_note.view, "start_note_editing")
                    else None,
                )

                is_collapsed = bool(target_note.get_property("collapsed"))
                collapse_label = "Expand Note" if is_collapsed else "Collapse Note"
                collapse_act = menu.addAction(collapse_label)
                collapse_act.triggered.connect(
                    lambda: target_note.view.toggle_collapse()
                    if hasattr(target_note, "view") and hasattr(target_note.view, "toggle_collapse")
                    else None
                )

                del_note_act = menu.addAction("Delete Note")
                del_note_act.setShortcut(QKeySequence("Delete"))
                del_note_act.setShortcutVisibleInContextMenu(True)
                del_note_act.triggered.connect(
                    lambda: (self.graph.delete_nodes([target_note]), self._mark_dirty_and_schedule_save())
                )
                menu.addSeparator()

            if target_group is not None and target_note is None:
                if not target_group.selected():
                    self.graph.clear_selection()
                    target_group.set_selected(True)
                    self._update_run_button_state()
                run_grp_act = menu.addAction(f"Run Group '{target_group.name()}'")
                run_grp_act.triggered.connect(lambda: self.run_group_nodes(target_group))

                color_menu = menu.addMenu("Group Colour")
                cur_c = target_group.color()
                cur_rgb = (int(cur_c[0]), int(cur_c[1]), int(cur_c[2])) if cur_c and len(cur_c) >= 3 else DEFAULT_GROUP_COLOR
                for cname, (cr, cg, cb) in GROUP_DARK_COLORS:
                    c_act = color_menu.addAction(
                        self._create_color_swatch_icon(cr, cg, cb, selected=((cr, cg, cb) == cur_rgb)),
                        cname,
                    )
                    c_act.triggered.connect(
                        lambda checked=False, grp=target_group, rgb=(cr, cg, cb): self._apply_color_to_group(grp, rgb)
                    )

                del_grp_act = menu.addAction("Remove Group Box")
                del_grp_act.triggered.connect(lambda: self._delete_group_node(target_group))
                menu.addSeparator()

            # Empty space context menu
            has_selected = len(selected_nodes) > 0
            if not has_selected:
                add_menu_item("Run Process Flow", "F5", self._on_run_flow)
            else:
                add_menu_item("Run Selected", "F5", self.run_selected_queries)

            menu.addSeparator()
            add_menu_item("Create Query", "q", lambda: self._on_create_query_at_pos(scene_pos))
            add_menu_item("Import Files", "i", lambda: self._on_add_import_csv(pos=(scene_pos.x(), scene_pos.y())))
            add_menu_item("Create Group", "g", lambda: self._on_add_group_box(pos=(scene_pos.x(), scene_pos.y())))
            add_menu_item("Create Note", "n", lambda: self._on_add_note(pos=(scene_pos.x(), scene_pos.y())))

            menu.addSeparator()
            add_menu_item("Auto Layout H", "h", lambda: self._auto_layout("horizontal"))
            add_menu_item("Auto Layout V", "v", lambda: self._auto_layout("vertical"))
            add_menu_item("Fit Graph", "f", self._fit_graph_to_canvas)

            menu.addSeparator()
            add_menu_item("Deselect", "d", self._on_deselect_all)

        global_pt = viewer.viewport().mapToGlobal(viewport_pos) if hasattr(viewer, "viewport") and viewer.viewport() else viewer.mapToGlobal(viewport_pos)
        menu.exec(global_pt)

    def _on_create_query_at_pos(self, scene_pos: QtCore.QPointF) -> None:
        """Prompt to create a new query node at specified scene position."""
        name, ok = QInputDialog.getText(
            self,
            "Create Query",
            "Enter new query name (without .sql extension):",
        )
        if ok and name.strip():
            query_name = name.strip()
            if self.app_controller:
                self.app_controller.add_query(query_name)
                self.report = self.app_controller.active_report or self.report
                self._refresh_left_queries()
            self.add_query_to_canvas(query_name, pos=(scene_pos.x(), scene_pos.y()))

    def _on_deselect_all(self) -> None:
        """Deselect all nodes and items in the scene cleanly without duplicate selectionChanged triggers."""
        viewer = self.graph.viewer()
        scene = viewer.scene() if viewer else None
        if scene:
            scene.blockSignals(True)
            try:
                self.graph.clear_selection()
                if scene.selectedItems():
                    scene.clearSelection()
            finally:
                scene.blockSignals(False)
        else:
            self.graph.clear_selection()
        self._update_run_button_state()

    def _on_select_all(self) -> None:
        """Select all nodes on the canvas (or select all inside focused widget/preview table)."""
        focus_w = QtWidgets.QApplication.focusWidget()
        if isinstance(focus_w, (QLineEdit, QTextEdit, QPlainTextEdit, QtWidgets.QAbstractItemView)):
            if hasattr(focus_w, "selectAll"):
                focus_w.selectAll()
            return
        scene = self.graph.viewer().scene() if self.graph.viewer() else None
        if scene and scene.focusItem() and isinstance(scene.focusItem(), (QtWidgets.QGraphicsTextItem, QtWidgets.QGraphicsProxyWidget)):
            return

        for node in self.graph.all_nodes():
            node.set_selected(True)
        self._update_run_button_state()

    def _build_ui(self) -> None:
        # Center Toolbar (confined to middle canvas panel so side panels and SQL panel extend to the top edge)
        self.toolbar = QToolBar("Flow Actions", self)
        self.toolbar.setMovable(False)
        self.toolbar.setMinimumWidth(120)
        toolbar = self.toolbar

        self.save_btn = QPushButton("💾")
        self.save_btn.setFixedSize(32, 32)
        self.save_btn.setStyleSheet("QPushButton { font-size: 18px; padding: 0px; margin: 0px; }")
        self.save_btn.setToolTip("Save Process Flow (Ctrl+S)")
        self.save_btn.clicked.connect(self._on_save)
        self.save_act = toolbar.addWidget(self.save_btn)

        # Standard gap between save button and auto-save checkbox
        self._toolbar_gap = QWidget(self)
        self._toolbar_gap.setFixedWidth(8)
        self.gap_act = toolbar.addWidget(self._toolbar_gap)

        self.auto_save_cb = QCheckBox("Auto-Save", self)
        self.auto_save_cb.setChecked(self.auto_save_enabled)
        self.auto_save_cb.setToolTip("Automatically save process flow and SQL files when changes are made")
        self.auto_save_cb.toggled.connect(self._on_auto_save_toggled)
        self.auto_save_act = toolbar.addWidget(self.auto_save_cb)

        self.sep_run_act = toolbar.addSeparator()

        self.run_flow_btn = QPushButton("▶ Run Flow")
        self.run_flow_btn.setStyleSheet(
            "QPushButton { font-weight: bold; padding: 3px 10px; border-radius: 3px; }"
            "QPushButton:enabled { background-color: #16a34a; color: white; }"
            "QPushButton:enabled:hover { background-color: #15803d; }"
        )
        self.run_flow_btn.setToolTip("Execute process flow queries in dependency order (F5)")
        self.run_flow_btn.clicked.connect(self._on_run_flow_button_clicked)
        self.run_flow_act = toolbar.addWidget(self.run_flow_btn)

        self.sep_tools_act = toolbar.addSeparator()

        self.import_files_btn = QPushButton("📥 Import Files")
        self.import_files_btn.setToolTip("Add an Import Files node to load CSV or Excel files into BigQuery tables")
        self.import_files_btn.clicked.connect(self._on_add_import_csv)
        self.import_files_act = toolbar.addWidget(self.import_files_btn)

        self.add_group_btn = QPushButton("Add Group")
        self.add_group_btn.setIcon(self._create_group_toolbar_icon())
        self.add_group_btn.setIconSize(QtCore.QSize(18, 18))
        self.add_group_btn.setToolTip("Add a Group Box around selected nodes or on the canvas (G)")
        self.add_group_btn.clicked.connect(lambda: self._on_add_group_box())
        self.add_group_act = toolbar.addWidget(self.add_group_btn)

        self.add_note_btn = QPushButton("📝 Add Note")
        self.add_note_btn.setToolTip("Add a text note to the canvas (N)")
        self.add_note_btn.clicked.connect(lambda: self._on_add_note())
        self.add_note_act = toolbar.addWidget(self.add_note_btn)

        self.sep_logs_act = toolbar.addSeparator()

        self.logs_btn = QPushButton("📜 Logs")
        self.logs_btn.setToolTip("View Execution Logs for this Process Flow")
        self.logs_btn.clicked.connect(lambda: self._on_open_logs())
        self.logs_act = toolbar.addWidget(self.logs_btn)

        self.open_folder_btn = QPushButton("📁")
        self.open_folder_btn.setFixedSize(25, 25)
        self.open_folder_btn.setStyleSheet("QPushButton { font-size: 16px; padding: 0px; margin: 0px; }")
        self.open_folder_btn.setToolTip("Open Report Folder in File Browser")
        self.open_folder_btn.clicked.connect(self._on_open_report_folder)
        self.open_folder_act = toolbar.addWidget(self.open_folder_btn)

        # Spacer to push right-aligned buttons to far right of toolbar
        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.spacer_act = toolbar.addWidget(spacer)

        # Overflow menu button for narrow middle-panel widths ('»')
        self.overflow_btn = QToolButton(self)
        self.overflow_btn.setText("»")
        self.overflow_btn.setFixedSize(28, 28)
        self.overflow_btn.setToolTip("More Toolbar Actions")
        self.overflow_btn.setStyleSheet(
            "QToolButton { font-size: 15px; font-weight: bold; padding: 0px; }"
            "QToolButton::menu-indicator { image: none; width: 0px; }"
        )
        self.overflow_btn.setPopupMode(QToolButton.InstantPopup)
        self.overflow_menu = QMenu(self.overflow_btn)
        self.overflow_btn.setMenu(self.overflow_menu)
        self.overflow_act = toolbar.addWidget(self.overflow_btn)
        self.overflow_act.setVisible(False)

        # Appearance dropdown menu button
        self.appearance_btn = QToolButton(self)
        self.appearance_btn.setText("⋮")
        self.appearance_btn.setFixedSize(28, 28)
        self.appearance_btn.setToolTip("Appearance")
        self.appearance_btn.setStyleSheet(
            "QToolButton { font-size: 16px; font-weight: bold; padding: 0px; }"
            "QToolButton::menu-indicator { image: none; width: 0px; }"
        )
        self.appearance_btn.setPopupMode(QToolButton.InstantPopup)
        appearance_menu = QMenu(self.appearance_btn)

        class LowercaseGreyShortcutStyle(QProxyStyle):
            def drawControl(self, element, opt, p, widget=None):
                if element == QStyle.CE_MenuItem and isinstance(opt, QStyleOptionMenuItem):
                    opt_copy = QStyleOptionMenuItem(opt)
                    # Let the menu draw background and base text without the native shortcut text
                    shortcut_str = opt.text.split("\t")[-1] if "\t" in opt.text else ""
                    if shortcut_str:
                        opt_copy.text = opt.text.split("\t")[0]
                    super().drawControl(element, opt_copy, p, widget)

                    if shortcut_str:
                        p.save()
                        p.setFont(opt.font)
                        p.setPen(QColor("#9ca3af") if not (opt.state & QStyle.State_Selected) else QColor("#d1d5db"))
                        # Align to the right edge with standard right padding (12px)
                        text_rect = opt.rect.adjusted(0, 0, -12, 0)
                        p.drawText(text_rect, Qt.AlignRight | Qt.AlignVCenter | Qt.TextSingleLine, shortcut_str.lower())
                        p.restore()
                        return
                super().drawControl(element, opt, p, widget)

        self._appearance_menu_style = LowercaseGreyShortcutStyle()
        self._appearance_menu_style.setParent(appearance_menu)
        appearance_menu.setStyle(self._appearance_menu_style)

        action_layout_h = appearance_menu.addAction("Auto Layout (Horizontal)\th")
        action_layout_h.triggered.connect(lambda: self._auto_layout("horizontal"))

        action_layout_v = appearance_menu.addAction("Auto Layout (Vertical)\tv")
        action_layout_v.triggered.connect(lambda: self._auto_layout("vertical"))

        appearance_menu.addSeparator()

        action_fit = appearance_menu.addAction("Fit Graph\tf")
        action_fit.triggered.connect(self._fit_graph_to_canvas)

        appearance_menu.addSeparator()

        self.action_full_table_names = appearance_menu.addAction("Full Table Address")
        self.action_full_table_names.setCheckable(True)
        self.action_full_table_names.setChecked(self.show_full_table_names)
        self.action_full_table_names.triggered.connect(self._toggle_table_names_display)

        self.appearance_btn.setMenu(appearance_menu)
        toolbar.addWidget(self.appearance_btn)

        # Built-in SQL Editor / Results Preview panel toggle button ('☰')
        self.sql_panel_btn = QPushButton("☰", self)
        self.sql_panel_btn.setFixedSize(28, 28)
        self.sql_panel_btn.setCheckable(True)
        self.sql_panel_btn.setChecked(self._sql_panel_open)
        self.sql_panel_btn.setToolTip("SQL Editor / Results Preview")
        self.sql_panel_btn.setStyleSheet(
            "QPushButton { font-size: 15px; padding: 0px; }"
            "QPushButton:checked { background-color: #2b78e4; color: white; border: 1px solid #3b82f6; }"
        )
        self.sql_panel_btn.clicked.connect(self._on_toggle_sql_panel)
        self.sql_panel_act = toolbar.addWidget(self.sql_panel_btn)
        self.sql_panel_act.setVisible(not self._sql_panel_open)

        # Main splitter layout: Left Panel | Center Area ([Toolbar + Canvas] | SQL Panel) | Right Panel
        self.splitter = QSplitter(Qt.Horizontal, self)

        # Left Panel (Reports & Process Flows tree + bottom Auth/Settings/Sync controls)
        self.left_panel = ReportFlowTreePanel(self)
        self.left_panel.process_flow_selected.connect(self._on_tree_process_flow_selected)
        self.left_panel.add_report_requested.connect(self._on_add_report)
        self.left_panel.rename_report_requested.connect(self._on_rename_report)
        self.left_panel.remove_report_requested.connect(self._on_remove_report)
        self.left_panel.add_flow_requested.connect(self._on_add_process_flow)
        self.left_panel.rename_flow_requested.connect(self._on_rename_process_flow)
        self.left_panel.remove_flow_requested.connect(self._on_remove_process_flow)
        self.left_panel.auth_requested.connect(self._on_auth_login)
        self.left_panel.reconnect_bigquery_requested.connect(self._on_reconnect_bigquery)
        self.left_panel.settings_requested.connect(self._on_open_settings)
        self.left_panel.sync_requested.connect(self._on_manual_sync)
        self._bq_status_changed.connect(self._apply_bigquery_status)

        def _emit_bq_status(status: BigQueryConnectionStatus) -> None:
            try:
                self._bq_status_changed.emit(status)
            except RuntimeError:
                pass

        self._bq_status_listener = _emit_bq_status
        register_connection_status_listener(self._bq_status_listener)
        self._apply_bigquery_status(get_bigquery_connection_status(), announce=False)
        self.left_panel.collapse_toggled.connect(self._on_left_panel_collapse_toggled)
        self.left_panel.pinned_reports_changed.connect(self._on_pinned_reports_changed)
        if self.app_controller and self.app_controller.repo:
            raw_pinned = self.app_controller.repo.get_setting("pinned_reports", "[]")
            try:
                pinned_list = json.loads(raw_pinned)
                if isinstance(pinned_list, list):
                    self.left_panel.set_pinned_reports([str(x) for x in pinned_list if x])
            except Exception:
                pass
        self.splitter.addWidget(self.left_panel)

        # Center Panel: Toolbar + Node Graph Canvas Widget
        self.graph_widget = self.graph.widget
        viewer = self.graph.viewer()
        viewer.setAcceptDrops(True)
        if hasattr(viewer, "viewport") and viewer.viewport():
            viewer.viewport().setAcceptDrops(True)
            viewer.viewport().installEventFilter(self)
        viewer.installEventFilter(self)
        self.graph_widget.setAcceptDrops(True)
        self.graph_widget.installEventFilter(self)
        self.installEventFilter(self)
        self.graph.data_dropped.connect(self._on_graph_data_dropped)

        # Top-left expandable parameter overlay on the canvas (parented to graph_widget so zoom/pan does not move it)
        self.param_overlay = CanvasParameterOverlay(self.graph_widget)
        self.param_overlay.move(14, 14)
        self.param_overlay.show()
        self.param_overlay.raise_()

        # Lower-right collapsible execution status & progress tab
        self.execution_tab = FlowExecutionTab(self.graph_widget, editor_window=self)
        self.execution_tab.hide()
        self.execution_tab.run_state_changed.connect(self._update_run_button_state)
        self.execution_tab.previews_cached.connect(self._on_previews_cached)

        # Center Area: [Middle Canvas Panel (Toolbar + Graph)] + [Built-in SQL Editor Panel]
        self.canvas_panel = QWidget(self)
        canvas_layout = QVBoxLayout(self.canvas_panel)
        canvas_layout.setContentsMargins(0, 0, 0, 0)
        canvas_layout.setSpacing(0)
        canvas_layout.addWidget(self.toolbar)
        canvas_layout.addWidget(self.graph_widget, 1)
        self.toolbar.installEventFilter(self)
        self.canvas_panel.installEventFilter(self)

        self.sql_editor_panel = SqlEditorPanel(self)
        self.sql_editor_panel.set_auto_save_enabled(self.auto_save_enabled)
        self.sql_editor_panel.set_preview_cache(self.result_preview_cache, self._get_preview_row_limit)
        self.sql_editor_panel.save_requested.connect(self._on_sql_panel_save_requested)
        self.sql_editor_panel.auto_save_requested.connect(self._on_sql_panel_auto_save_requested)
        self.sql_editor_panel.dry_run_requested.connect(self._on_sql_panel_dry_run_requested)
        self.sql_editor_panel.run_requested.connect(self._on_sql_panel_run_requested)
        self.sql_editor_panel.external_reload_requested.connect(self._on_sql_panel_external_reload)
        self.sql_editor_panel.external_ignore_requested.connect(self._on_sql_panel_external_ignore)
        self.sql_editor_panel.external_overwrite_requested.connect(self._on_sql_panel_external_overwrite)
        self.sql_editor_panel.close_requested.connect(lambda: self._on_toggle_sql_panel(False))
        self.sql_editor_panel.setVisible(self._sql_panel_open)

        self.center_splitter = QSplitter(Qt.Horizontal, self)
        self.center_splitter.addWidget(self.canvas_panel)
        self.center_splitter.addWidget(self.sql_editor_panel)
        self.center_splitter.setCollapsible(0, False)
        self.center_splitter.setCollapsible(1, False)
        self.center_splitter.setStretchFactor(0, 1)
        self.center_splitter.setStretchFactor(1, 0)
        self.center_splitter.splitterMoved.connect(self._on_center_splitter_moved)

        self.center_panel = QWidget(self)
        center_layout = QVBoxLayout(self.center_panel)
        center_layout.setContentsMargins(0, 0, 0, 0)
        center_layout.setSpacing(0)
        center_layout.addWidget(self.center_splitter)
        self.splitter.addWidget(self.center_panel)

        # Right Panel (Query management & Drag-and-Drop)
        self.right_panel = QueryManagementPanel(self)
        self.right_panel.query_added.connect(self._on_query_added)
        self.right_panel.query_removed.connect(self._on_query_removed)
        self.right_panel.query_renamed.connect(self._on_query_renamed)
        self.right_panel.query_double_clicked.connect(self._open_query_file)
        self.right_panel.query_run_requested.connect(self._on_run_standalone_query)
        self.right_panel.collapse_toggled.connect(self._on_right_panel_collapse_toggled)
        self.splitter.addWidget(self.right_panel)

        self.splitter.setCollapsible(0, False)
        self.splitter.setCollapsible(1, False)
        self.splitter.setCollapsible(2, False)
        self.splitter.setStretchFactor(0, 0)
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setStretchFactor(2, 0)
        self.splitter.splitterMoved.connect(self._on_splitter_moved)

        # Populate side panels
        self._refresh_left_reports_tree()
        self._refresh_right_queries()

        # Set initial splitter sizes & collapsed states
        left_collapsed = False
        right_collapsed = False
        if self.app_controller and self.app_controller.repo:
            left_collapsed = self.app_controller.repo.get_setting("flow_editor_left_collapsed", "0") == "1"
            right_collapsed = self.app_controller.repo.get_setting("flow_editor_right_collapsed", "0") == "1"

        saved_sizes = self.flow_controller.get_splitter_sizes()
        if not saved_sizes and self.app_controller and self.app_controller.repo:
            repo_sizes = self.app_controller.repo.get_setting("flow_editor_splitter_sizes", "")
            if repo_sizes:
                try:
                    saved_sizes = [int(s) for s in repo_sizes.split(",") if s.strip()]
                except Exception:
                    saved_sizes = None

        if saved_sizes and len(saved_sizes) == 3:
            lw = int(saved_sizes[0])
            cw = int(saved_sizes[1])
            rw = int(saved_sizes[2])
            if not left_collapsed and lw < ReportFlowTreePanel.EXPANDED_MIN_WIDTH:
                lw = ReportFlowTreePanel.DEFAULT_EXPANDED_WIDTH
            if not right_collapsed and rw < QueryManagementPanel.EXPANDED_MIN_WIDTH:
                rw = QueryManagementPanel.DEFAULT_EXPANDED_WIDTH
            self._last_left_width = max(ReportFlowTreePanel.EXPANDED_MIN_WIDTH, lw)
            self._last_right_width = max(QueryManagementPanel.EXPANDED_MIN_WIDTH, rw)
            if left_collapsed:
                self.left_panel.set_collapsed(True)
                lw = ReportFlowTreePanel.COLLAPSED_WIDTH
            if right_collapsed:
                self.right_panel.set_collapsed(True)
                rw = QueryManagementPanel.COLLAPSED_WIDTH
            cw = max(300, cw)
            self.splitter.setSizes([lw, cw, rw])
        else:
            lw = ReportFlowTreePanel.COLLAPSED_WIDTH if left_collapsed else ReportFlowTreePanel.DEFAULT_EXPANDED_WIDTH
            rw = QueryManagementPanel.COLLAPSED_WIDTH if right_collapsed else QueryManagementPanel.DEFAULT_EXPANDED_WIDTH
            cw = 830
            if left_collapsed:
                self.left_panel.set_collapsed(True)
            if right_collapsed:
                self.right_panel.set_collapsed(True)
            self.splitter.setSizes([lw, cw, rw])

        if self._sql_panel_open:
            sql_w = max(SqlEditorPanel.MINIMUM_WIDTH, self._last_sql_panel_width)
            canvas_w = max(260, cw - sql_w)
            self.center_splitter.setSizes([canvas_w, sql_w])
        else:
            self.center_splitter.setSizes([cw, 0])

        self.setCentralWidget(self.splitter)

        # Status bar
        self.status_bar = QStatusBar(self)
        self.setStatusBar(self.status_bar)
        self.status_bar.showMessage("Pan: Drag empty space | Multi-select: Ctrl+Drag | Double-click node to edit SQL.")

        # Shortcuts for Save, Delete, Copy, and Paste
        self.save_shortcut = QShortcut(QKeySequence.Save, self)
        self.save_shortcut.activated.connect(self._on_save)
        self.del_shortcut = QShortcut(QKeySequence.Delete, self)
        self.del_shortcut.activated.connect(self._on_delete_selected)
        self.copy_shortcut = QShortcut(QKeySequence.Copy, self)
        self.copy_shortcut.activated.connect(self._on_copy_selected)
        self.paste_shortcut = QShortcut(QKeySequence.Paste, self)
        self.paste_shortcut.activated.connect(self._on_paste)
        self.select_all_shortcut = QShortcut(QKeySequence.SelectAll, self)
        self.select_all_shortcut.activated.connect(self._on_select_all)
        self._clipboard_query_name: Optional[str] = None

    def _setup_query_file_watcher(self) -> None:
        """Query file watching is centralized via app_controller.watcher."""
        pass

    def _on_query_file_modified(self, path: str = "") -> None:
        """Called when a query file is modified on disk."""
        self._sync_query_files_and_parameters()

    def _update_toolbar_overflow(self) -> None:
        """Move toolbar buttons that do not fit in the middle canvas width into an overflow menu."""
        if not hasattr(self, "toolbar") or not hasattr(self, "overflow_menu"):
            return

        avail_w = self.toolbar.width() or (self.canvas_panel.width() if hasattr(self, "canvas_panel") else 0)
        if avail_w <= 0:
            return

        fixed_w = (
            self.save_btn.sizeHint().width()
            + self._toolbar_gap.width()
            + self.auto_save_cb.sizeHint().width()
            + self.appearance_btn.sizeHint().width()
            + self.sql_panel_btn.sizeHint().width()
            + 36  # toolbar margins & item spacing
        )

        # Ordered collapsible items: (action, leading_sep_action, group_key, label_fn, callback, widget)
        collapsible_items = [
            (self.run_flow_act, self.sep_run_act, "run", lambda: self.run_flow_btn.text(), self._on_run_flow_button_clicked, self.run_flow_btn),
            (self.import_files_act, self.sep_tools_act, "tools", lambda: "📥 Import Files", self._on_add_import_csv, self.import_files_btn),
            (self.add_group_act, None, "tools", lambda: "Add Group", lambda: self._on_add_group_box(), self.add_group_btn),
            (self.add_note_act, None, "tools", lambda: "📝 Add Note", lambda: self._on_add_note(), self.add_note_btn),
            (self.logs_act, self.sep_logs_act, "logs", lambda: "📜 Logs", lambda: self._on_open_logs(), self.logs_btn),
            (self.open_folder_act, None, "logs", lambda: "📁 Open Report Folder", self._on_open_report_folder, self.open_folder_btn),
        ]

        # First determine whether any overflow occurs without reserving the '»' button
        item_widths = [w.sizeHint().width() + 6 for (_, _, _, _, _, w) in collapsible_items]
        sep_widths = {
            "run": 10,
            "tools": 10,
            "logs": 10,
        }
        total_needed = fixed_w + sum(item_widths) + sum(sep_widths.values())
        budget = avail_w if total_needed <= avail_w else max(0, avail_w - 34)

        used = fixed_w
        visible_flags: List[bool] = []
        seen_groups: set = set()
        overflowed = False
        for idx, (_act, _sep, grp, _lbl, _cb, _w) in enumerate(collapsible_items):
            if overflowed:
                visible_flags.append(False)
                continue
            extra_sep = sep_widths[grp] if grp not in seen_groups else 0
            needed = item_widths[idx] + extra_sep
            if used + needed <= budget:
                used += needed
                seen_groups.add(grp)
                visible_flags.append(True)
            else:
                overflowed = True
                visible_flags.append(False)

        self.overflow_menu.clear()
        group_has_visible = {"run": False, "tools": False, "logs": False}
        for is_vis, (act, _sep, grp, label_fn, cb, widget) in zip(visible_flags, collapsible_items):
            act.setVisible(is_vis)
            if is_vis:
                group_has_visible[grp] = True
            else:
                menu_act = self.overflow_menu.addAction(label_fn())
                menu_act.setEnabled(True)
                menu_act.triggered.connect(cb)

        self.sep_run_act.setVisible(group_has_visible["run"])
        self.sep_tools_act.setVisible(group_has_visible["tools"])
        self.sep_logs_act.setVisible(group_has_visible["logs"])
        self.overflow_act.setVisible(any(not v for v in visible_flags))

    def _on_splitter_moved(self, pos: int, index: int) -> None:
        """Track user-resized expanded widths of left and right panels."""
        sizes = self.splitter.sizes()
        if len(sizes) != 3:
            return
        if not self.left_panel.is_collapsed() and sizes[0] >= ReportFlowTreePanel.EXPANDED_MIN_WIDTH:
            self._last_left_width = sizes[0]
        if not self.right_panel.is_collapsed() and sizes[2] >= QueryManagementPanel.EXPANDED_MIN_WIDTH:
            self._last_right_width = sizes[2]
        self._update_toolbar_overflow()

    def _on_center_splitter_moved(self, pos: int, index: int) -> None:
        """Track user-resized width of the built-in SQL editor panel."""
        if not getattr(self, "_sql_panel_open", False) or not hasattr(self, "center_splitter"):
            return
        sizes = self.center_splitter.sizes()
        if len(sizes) == 2 and sizes[1] >= SqlEditorPanel.MINIMUM_WIDTH:
            self._last_sql_panel_width = sizes[1]
        self._update_toolbar_overflow()

    def _persist_sql_panel_state(self) -> None:
        """Persist SQL panel open/closed state and width in repository settings."""
        if self.app_controller and self.app_controller.repo:
            self.app_controller.repo.set_setting(
                "flow_editor_sql_panel_open",
                "1" if self._sql_panel_open else "0",
            )
            self.app_controller.repo.set_setting(
                "flow_editor_sql_panel_width",
                str(max(SqlEditorPanel.MINIMUM_WIDTH, int(self._last_sql_panel_width))),
            )

    def _on_toggle_sql_panel(self, checked: Optional[bool] = None) -> None:
        """Open or close the built-in SQL editor panel between the canvas and right Queries panel."""
        if not hasattr(self, "sql_editor_panel") or not hasattr(self, "center_splitter"):
            return

        new_open = bool(checked) if isinstance(checked, bool) else (not self._sql_panel_open)
        if not new_open and self.sql_editor_panel.is_dirty():
            if not self._prompt_unsaved_sql_panel_changes():
                if hasattr(self, "sql_panel_btn"):
                    self.sql_panel_btn.setChecked(True)
                return

        self._sql_panel_open = new_open
        if hasattr(self, "sql_panel_btn"):
            self.sql_panel_btn.setChecked(new_open)
        if hasattr(self, "sql_panel_act"):
            self.sql_panel_act.setVisible(not new_open)

        if new_open:
            self.sql_editor_panel.setVisible(True)
            total_w = self.center_splitter.width() or self.center_panel.width() or 830
            target_sql_w = max(SqlEditorPanel.MINIMUM_WIDTH, self._last_sql_panel_width)
            canvas_w = max(260, total_w - target_sql_w)
            self.center_splitter.setSizes([canvas_w, target_sql_w])
            self._sync_sql_panel_with_selection(force_reload=True)
        else:
            sizes = self.center_splitter.sizes()
            if len(sizes) == 2 and sizes[1] >= SqlEditorPanel.MINIMUM_WIDTH:
                self._last_sql_panel_width = sizes[1]
            self.sql_editor_panel.setVisible(False)
            self.center_splitter.setSizes([max(300, sum(sizes) if sizes else 830), 0])

        self._persist_sql_panel_state()
        self._update_toolbar_overflow()

    def _on_left_panel_collapse_toggled(self, is_collapsed: bool) -> None:
        """Adjust splitter widths when left panel collapses to 32px rail or expands."""
        sizes = list(self.splitter.sizes())
        if len(sizes) != 3:
            return
        if is_collapsed:
            if sizes[0] >= ReportFlowTreePanel.EXPANDED_MIN_WIDTH:
                self._last_left_width = sizes[0]
            delta = max(0, sizes[0] - ReportFlowTreePanel.COLLAPSED_WIDTH)
            self.splitter.setSizes([ReportFlowTreePanel.COLLAPSED_WIDTH, sizes[1] + delta, sizes[2]])
        else:
            target_w = max(ReportFlowTreePanel.EXPANDED_MIN_WIDTH, self._last_left_width)
            delta = target_w - sizes[0]
            self.splitter.setSizes([target_w, max(300, sizes[1] - delta), sizes[2]])
        if self.app_controller and self.app_controller.repo:
            self.app_controller.repo.set_setting("flow_editor_left_collapsed", "1" if is_collapsed else "0")
        self._update_toolbar_overflow()

    def _on_right_panel_collapse_toggled(self, is_collapsed: bool) -> None:
        """Adjust splitter widths when right panel collapses to 32px rail or expands."""
        sizes = list(self.splitter.sizes())
        if len(sizes) != 3:
            return
        if is_collapsed:
            if sizes[2] >= QueryManagementPanel.EXPANDED_MIN_WIDTH:
                self._last_right_width = sizes[2]
            delta = max(0, sizes[2] - QueryManagementPanel.COLLAPSED_WIDTH)
            self.splitter.setSizes([sizes[0], sizes[1] + delta, QueryManagementPanel.COLLAPSED_WIDTH])
        else:
            target_w = max(QueryManagementPanel.EXPANDED_MIN_WIDTH, self._last_right_width)
            delta = target_w - sizes[2]
            self.splitter.setSizes([sizes[0], max(300, sizes[1] - delta), target_w])
        if self.app_controller and self.app_controller.repo:
            self.app_controller.repo.set_setting("flow_editor_right_collapsed", "1" if is_collapsed else "0")
        self._update_toolbar_overflow()

    def _toggle_left_panel(self) -> None:
        """Collapse or expand left Reports & Process Flows panel."""
        self.left_panel.set_collapsed(not self.left_panel.is_collapsed(), emit_signal=True)

    def _toggle_right_panel(self) -> None:
        """Collapse or expand right Queries panel."""
        self.right_panel.set_collapsed(not self.right_panel.is_collapsed(), emit_signal=True)

    def _toggle_table_names_display(self) -> None:
        """Toggle full table address vs short table name across all TableBoxNodes."""
        self.show_full_table_names = self.action_full_table_names.isChecked()
        for node in self.graph.all_nodes():
            if isinstance(node, TableBoxNode) or node.type_ == "reporting.nodes.TableBoxNode":
                node.set_display_mode(self.show_full_table_names)
        if hasattr(self, "sql_editor_panel") and self.sql_editor_panel.is_showing_results_preview():
            self._sync_sql_panel_with_selection(force_reload=True)

    def _fit_graph_to_canvas(self) -> None:
        """Fit nodes into the available canvas.

        If nodes are selected, fits around selected nodes.
        If nothing is selected, fits around all nodes.
        """
        viewer = self.graph.viewer()
        selected = self.graph.selected_nodes()
        nodes = selected if selected else self.graph.all_nodes()
        if not nodes:
            return

        node_items = [n.view for n in nodes if hasattr(n, "view") and n.view]
        if not node_items:
            return

        combined_rect = viewer._combined_rect(node_items)
        if combined_rect.isNull() or combined_rect.isEmpty():
            return

        # Add generous padding so nodes are never cut off by canvas edges
        padded_rect = combined_rect.adjusted(-60, -60, 60, 60)
        viewer._scene_range = QtCore.QRectF(padded_rect)
        viewer._update_scene()
        if hasattr(viewer, "_sync_scene_range_preserving_scale"):
            fitted_scale = float(viewer.transform().m11())
            if fitted_scale > 1e-6:
                viewer._sync_scene_range_preserving_scale(fitted_scale, padded_rect.center())

    def _get_working_query(self, query_name: str) -> Optional[QueryInfo]:
        """Find a QueryInfo by current working name or original name, respecting pending renames."""
        # Check direct lookup first
        qinfo = self.report.get_query(query_name)
        if qinfo:
            return qinfo
        # Check if query_name is a working new name mapped from an original name
        for orig_name, curr_name in self._pending_query_renames.items():
            if curr_name == query_name:
                orig_q = self.report.get_query(orig_name)
                if orig_q:
                    # Return shallow copy with working name
                    from dataclasses import replace
                    return replace(orig_q, name=curr_name)
        return None

    def _get_active_report_key(self) -> Optional[str]:
        """Return the active report display key used in app_controller.reports_by_key."""
        if not self.app_controller or not getattr(self, "_has_active_report", True) or not self.report:
            return None
        for k, r in self.app_controller.reports_by_key.items():
            if r.folder_path == self.report.folder_path:
                return k
        for k, r in self.app_controller.reports_by_key.items():
            if r.name == self.report.name:
                return k
        return self.report.name

    def _refresh_left_reports_tree(self) -> None:
        """Populate/refresh the left Reports & Process Flows tree panel."""
        if not hasattr(self, "left_panel") or not self.app_controller:
            return
        rep_key = self._get_active_report_key()
        flow_name = self.flow_controller.flow_name if (getattr(self, "_has_active_report", True) and self.flow_controller) else None
        self.left_panel.set_reports_tree(
            self.app_controller.reports_by_key,
            active_report_key=rep_key,
            active_flow_name=flow_name,
        )
        self.left_panel.set_sync_visible(not self.app_controller.get_auto_scan())

    def _refresh_right_queries(self) -> None:
        """Update the list of available queries in the right panel, respecting pending renames."""
        if not hasattr(self, "right_panel"):
            return
        if not getattr(self, "_has_active_report", True) or not self.report:
            self.right_panel.set_queries([])
            return
        query_names = []
        for q in self.report.queries:
            name = self._pending_query_renames.get(q.name, q.name)
            query_names.append(name)
        self.right_panel.set_queries(query_names)

    _refresh_left_queries = _refresh_right_queries

    def _sync_all_query_csv_comments(self) -> None:
        """Ensure active query files in the current flow have synchronized # output: comments."""
        if not self.report or not self.report.folder_path:
            return
        active_qnames = {
            n.get_property("query_name") or n.name()
            for n in self.graph.all_nodes()
            if isinstance(n, QueryNode) or getattr(n, "type_", "") == "reporting.nodes.QueryNode"
        }
        for qname in active_qnames:
            q = self._get_working_query(qname)
            if q:
                q.ensure_parsed(force=True)
                if q.output_csv_tables:
                    self.flow_controller.set_csv_filename(q.name, ", ".join(q.output_csv_tables))
                else:
                    flow_csvs = self.flow_controller.get_csv_filenames()
                    flow_csvs.pop(q.name, None)

        # Update any active CSV nodes on canvas immediately
        for node in self.graph.all_nodes():
            if isinstance(node, TableBoxNode) or getattr(node, "type_", "") == "reporting.nodes.TableBoxNode":
                btype = node.get_property("box_type") or getattr(getattr(node, "view", None), "table_box_type", "")
                if btype == "Output CSV":
                    qname = node.get_property("query_owner") or node.name().replace(" [CSV]", "").strip()
                    qinfo = self._get_working_query(qname)
                    if qinfo and qinfo.output_csv_tables:
                        node.setup_as_csv_output(qinfo.output_csv_tables)
                        node.set_display_mode(self.show_full_table_names)

    def _sync_query_files_and_parameters(self) -> None:
        """Reload active query parameters and CSV comments from disk if modified, updating canvas nodes and overlay."""
        if not self.report:
            return

        active_qnames = {
            n.get_property("query_name") or n.name()
            for n in self.graph.all_nodes()
            if isinstance(n, QueryNode) or getattr(n, "type_", "") == "reporting.nodes.QueryNode"
        }
        if not active_qnames:
            return

        has_table_changes = False
        has_param_changes = False
        has_csv_changes = False

        for qname in active_qnames:
            q = self._get_working_query(qname)
            if not q or not q.file_path or not q.file_path.exists():
                continue
            try:
                mtime = q.file_path.stat().st_mtime
                if mtime != getattr(q, "mtime", None):
                    old_tables = (list(q.input_tables), list(q.output_tables))
                    old_params = [p.name for p in q.parameters]
                    old_csvs = list(q.output_csv_tables)

                    q.ensure_parsed(force=True)

                    if (list(q.input_tables), list(q.output_tables)) != old_tables:
                        has_table_changes = True
                    if [p.name for p in q.parameters] != old_params:
                        has_param_changes = True
                    if q.output_csv_tables != old_csvs:
                        has_csv_changes = True
                        if q.output_csv_tables:
                            self.flow_controller.set_csv_filename(q.name, ", ".join(q.output_csv_tables))
                        else:
                            flow_csvs = self.flow_controller.get_csv_filenames()
                            flow_csvs.pop(q.name, None)

                    # Update node on canvas if present
                    for node in self.graph.all_nodes():
                        if isinstance(node, QueryNode) or getattr(node, "type_", "") == "reporting.nodes.QueryNode":
                            n_qname = node.get_property("query_name") or node.name()
                            if n_qname == q.name:
                                node.set_parameters(q.parameter_names)
            except Exception as e:
                logger.debug(f"Error syncing query file {q.file_path}: {e}")

        self._check_active_sql_file_external_changes()

        if has_csv_changes:
            for node in self.graph.all_nodes():
                if isinstance(node, TableBoxNode) or getattr(node, "type_", "") == "reporting.nodes.TableBoxNode":
                    btype = node.get_property("box_type") or getattr(getattr(node, "view", None), "table_box_type", "")
                    if btype == "Output CSV":
                        qname = node.get_property("query_owner") or node.name().replace(" [CSV]", "").strip()
                        qinfo = self._get_working_query(qname)
                        if qinfo and qinfo.output_csv_tables:
                            node.setup_as_csv_output(qinfo.output_csv_tables)
                            node.set_display_mode(self.show_full_table_names)

        self._setup_query_file_watcher()

        if has_table_changes or has_csv_changes:
            self._sync_graph_topology()
        elif has_param_changes:
            self._refresh_parameter_overlay()

    def _refresh_parameter_overlay(self) -> None:
        """Refresh flow parameter overlay with all unique parameters from active canvas queries."""
        if hasattr(self, "param_overlay"):
            active_qnames = [
                n.get_property("query_name") or n.name()
                for n in self.graph.all_nodes()
                if isinstance(n, QueryNode) or getattr(n, "type_", "") == "reporting.nodes.QueryNode"
            ]

            unique_params: List[str] = []
            seen: set = set()
            for qn in active_qnames:
                wq = self._get_working_query(qn)
                if wq:
                    if not wq.parameters and wq.file_path and wq.file_path.exists():
                        try:
                            from reporting_app.core.sql_parser import scan_query_parameters
                            content = wq.file_path.read_text(encoding="utf-8", errors="replace")
                            p_names = scan_query_parameters(content)
                            wq.parameters = [QueryParameter(name=p) for p in p_names]
                        except Exception:
                            pass
                    for p in wq.parameters:
                        if p.name not in seen:
                            seen.add(p.name)
                            unique_params.append(p.name)

            date_opt_defaults = self.flow_controller.flow_data.get("parameter_date_options", {})
            sel_date_param = self.flow_controller.get_selected_filename_date_param()
            has_rep_date = self.flow_controller.flow_data.get(
                "has_report_date",
                "Report Date" in self.flow_controller.parameter_defaults,
            )
            if hasattr(self.param_overlay, "_has_report_date") and self.param_overlay._has_report_date:
                has_rep_date = True

            self.param_overlay.set_parameters(
                unique_params,
                current_defaults=self.flow_controller.parameter_defaults,
                date_option_defaults=date_opt_defaults,
                selected_filename_date_param=sel_date_param,
                has_report_date=has_rep_date,
            )
            self.param_overlay.move(14, 14)
            self.param_overlay.raise_()

    def showEvent(self, event: QShowEvent) -> None:
        """Ensure parameter overlay and toolbar overflow state are updated when editor is shown."""
        super().showEvent(event)
        if hasattr(self, "param_overlay"):
            self.param_overlay.move(14, 14)
            self.param_overlay.raise_()
        self._refresh_parameter_overlay()
        self._update_toolbar_overflow()

    def changeEvent(self, event: QEvent) -> None:
        """Detect window focus/activation to sync any external query file edits immediately."""
        super().changeEvent(event)
        if event.type() == QEvent.ActivationChange and self.isActiveWindow():
            self._sync_query_files_and_parameters()

    def _load_initial_graph(self) -> None:
        """Load saved session or automatically add flow queries if brand new."""
        if not getattr(self, "_has_active_report", True):
            self._suppress_dirty = True
            try:
                self._refresh_parameter_overlay()
            finally:
                self._suppress_dirty = False
                self._is_dirty = False
                self._update_dirty_ui()
            return

        flow_queries = set(self.flow_controller.get_query_names())
        session_data = self.flow_controller.get_graph_session()
        if session_data and "nodes" in session_data:
            for ndata in session_data["nodes"].values():
                if isinstance(ndata, dict) and ndata.get("type_") == "reporting.nodes.QueryNode":
                    qn = ndata.get("custom", {}).get("query_name") or ndata.get("name")
                    if qn:
                        flow_queries.add(qn)
        if self.report and flow_queries:
            self.report.ensure_queries_parsed(flow_queries)

        view_state = self.flow_controller.get_view_state()
        viewer = self.graph.viewer()

        def apply_view_state():
            try:
                if not getattr(self, "_is_closing", False) and hasattr(self, "graph"):
                    self._fit_graph_to_canvas()
            except RuntimeError:
                pass

        self._suppress_dirty = True
        try:
            if session_data and "nodes" in session_data and session_data["nodes"]:
                try:
                    self.graph.deserialize_session(session_data)
                    # Re-apply text, display mode, and query parameters to restored nodes
                    for node in self.graph.all_nodes():
                        if isinstance(node, TableBoxNode) or getattr(node, "type_", "") == "reporting.nodes.TableBoxNode":
                            btype = node.get_property("box_type") or "Table Box"
                            if hasattr(node, "view") and hasattr(node.view, "set_custom_title"):
                                node.view.set_custom_title(btype)
                            if btype == "Output CSV":
                                qname = node.get_property("query_owner") or node.name().replace(" [CSV]", "").strip()
                                qinfo = self.report.get_query(qname)
                                if qinfo and qinfo.output_csv_tables:
                                    node.setup_as_csv_output(qinfo.output_csv_tables)
                            node.set_display_mode(self.show_full_table_names)
                            if not node.get_property("box_key"):
                                node.set_property("box_key", node.name())
                        elif isinstance(node, QueryNode) or getattr(node, "type_", "") == "reporting.nodes.QueryNode":
                            qname = node.get_property("query_name") or node.name()
                            qinfo = self.report.get_query(qname)
                            if qinfo:
                                node.set_parameters(qinfo.parameter_names)
                        elif isinstance(node, GroupBoxNode) or getattr(node, "type_", "") == "reporting.nodes.GroupBoxNode":
                            if hasattr(node, "view") and hasattr(node.view, "_sync_header_items"):
                                node.view._sync_header_items()
                        elif isinstance(node, NoteNode) or getattr(node, "type_", "") == "reporting.nodes.NoteNode":
                            note_text = node.get_property("note_text") or ""
                            if hasattr(node, "view") and hasattr(node.view, "set_note_text"):
                                node.view.set_note_text(note_text)
                            collapsed = bool(node.get_property("collapsed"))
                            if hasattr(node, "view") and hasattr(node.view, "set_collapsed"):
                                node.view.set_collapsed(collapsed, emit_signal=False)
                    # Re-apply custom noodle colors to all pipes in the restored scene
                    for item in self.graph.viewer().scene().items():
                        if isinstance(item, PipeItem):
                            item.reset()

                    # Deselect any nodes that might have been saved as selected
                    self.graph.clear_selection()
                    if self.graph.viewer().scene():
                        self.graph.viewer().scene().clearSelection()

                    # Refresh parameter overlay for active queries in the flow
                    self._refresh_parameter_overlay()

                    QtCore.QTimer.singleShot(100, apply_view_state)
                    return
                except Exception as e:
                    logger.error(f"Error restoring node session: {e}")

            # If empty session but query names exist in flow definition, create nodes for them
            flow_query_names = self.flow_controller.get_query_names()
            queries_to_add = [self.report.get_query(q) for q in flow_query_names if self.report.get_query(q)]
            csv_imports = self.flow_controller.get_csv_imports()
            if queries_to_add or csv_imports:
                ProcessFlowGraphBuilder.rebuild_graph(
                    self.graph,
                    queries_to_add,
                    self._node_positions,
                    self.show_full_table_names,
                    self.flow_controller.get_csv_filenames(),
                    import_csv_data=csv_imports,
                )

            # Refresh parameter overlay for active queries in the flow
            self._refresh_parameter_overlay()

            QtCore.QTimer.singleShot(100, apply_view_state)
        finally:
            self._suppress_dirty = False
            self._is_dirty = False
            self._update_dirty_ui()

    def _on_add_group_box(self, pos: Optional[Tuple[float, float]] = None, name: str = "Group Name") -> GroupBoxNode:
        """Add a visual GroupBoxNode to the canvas (wrapping selected nodes if any, or placed at pos)."""
        selected_non_groups = [
            n for n in self.graph.selected_nodes()
            if not (isinstance(n, GroupBoxNode) or getattr(n, "type_", "") == "reporting.nodes.GroupBoxNode")
        ]

        if not isinstance(pos, (list, tuple)) or len(pos) < 2:
            try:
                viewer = self.graph.viewer()
                vp = viewer.viewport()
                vp_w = vp.width() if vp else viewer.width()
                vp_h = vp.height() if vp else viewer.height()
                center_viewport = QPoint(vp_w // 2, vp_h // 2)
                scene_pt = viewer.mapToScene(center_viewport)
                node_pos = [float(scene_pt.x()) - 190.0, float(scene_pt.y()) - 125.0]
            except Exception:
                node_pos = [0.0, 0.0]
        else:
            node_pos = [float(pos[0]), float(pos[1])]

        gnode: GroupBoxNode = self.graph.create_node(
            "reporting.nodes.GroupBoxNode",
            name=name,
            pos=node_pos,
            selected=False,
        )
        # Keep the requested group name cleanly without unnecessary numbering if desired, or set_name
        if name:
            gnode.model.name = name
            if hasattr(gnode, "view") and gnode.view:
                gnode.view.name = name

        if selected_non_groups:
            try:
                gnode.wrap_nodes(selected_non_groups)
                if hasattr(gnode, "view") and hasattr(gnode.view, "_sync_header_items"):
                    gnode.view._sync_header_items()
            except Exception as e:
                logger.debug(f"Could not wrap selected nodes in group box: {e}")

        # Ensure inner nodes are not selected so toolbar Run mode is not altered
        self.graph.clear_selection()
        if self.graph.viewer().scene():
            self.graph.viewer().scene().clearSelection()
        gnode.set_selected(True)
        self._update_run_button_state()
        self._mark_dirty_and_schedule_save()
        return gnode

    def _on_add_note(
        self,
        pos: Optional[Tuple[float, float]] = None,
        name: str = "Note",
        text: str = "",
    ) -> NoteNode:
        """Add a text note to the canvas."""
        existing_names = {
            n.name() for n in self.graph.all_nodes()
            if isinstance(n, NoteNode) or getattr(n, "type_", "") == "reporting.nodes.NoteNode"
        }
        clean_name = name
        if clean_name in existing_names:
            idx = 2
            while f"{name} {idx}" in existing_names:
                idx += 1
            clean_name = f"{name} {idx}"

        if not isinstance(pos, (list, tuple)) or len(pos) < 2:
            try:
                viewer = self.graph.viewer()
                vp = viewer.viewport()
                vp_w = vp.width() if vp else viewer.width()
                vp_h = vp.height() if vp else viewer.height()
                center_viewport = QPoint(vp_w // 2, vp_h // 2)
                scene_pt = viewer.mapToScene(center_viewport)
                node_pos = [float(scene_pt.x()) - 100.0, float(scene_pt.y()) - 70.0]
            except Exception:
                node_pos = [0.0, 0.0]
        else:
            node_pos = [float(pos[0]), float(pos[1])]

        nnode: NoteNode = self.graph.create_node(
            "reporting.nodes.NoteNode",
            name=clean_name,
            pos=node_pos,
            selected=False,
        )
        if text:
            try:
                nnode.set_property("note_text", text, push_undo=False)
            except Exception:
                nnode.set_property("note_text", text)
            if hasattr(nnode, "view") and hasattr(nnode.view, "set_note_text"):
                nnode.view.set_note_text(text)

        self._node_positions[nnode.name()] = (float(node_pos[0]), float(node_pos[1]))

        self.graph.clear_selection()
        if self.graph.viewer().scene():
            self.graph.viewer().scene().clearSelection()
        nnode.set_selected(True)
        self._update_run_button_state()
        self._mark_dirty_and_schedule_save()
        return nnode

    def _apply_color_to_group(self, group_node: BaseNode, rgb: Tuple[int, int, int]) -> None:
        """Apply an RGB dark-mode colour to a GroupBoxNode and schedule save."""
        if not group_node:
            return
        r, g, b = int(rgb[0]), int(rgb[1]), int(rgb[2])
        group_node.set_color(r, g, b)
        self._mark_dirty_and_schedule_save()

    def _on_group_color_changed(self, node_id: str, rgb_list: list) -> None:
        """Handle group colour selection from the header colour palette popup."""
        if not rgb_list or len(rgb_list) < 3:
            return
        target_group = None
        for n in self.graph.all_nodes():
            if n.id == node_id or (hasattr(n, "view") and getattr(n.view, "id", None) == node_id):
                target_group = n
                break
        if target_group is not None:
            self._apply_color_to_group(target_group, (int(rgb_list[0]), int(rgb_list[1]), int(rgb_list[2])))

    def _on_note_text_changed(self, node_id: str, new_text: str) -> None:
        """Handle note body text edit signal from NoteNodeItem."""
        target_node = None
        for n in self.graph.all_nodes():
            if n.id == node_id or getattr(getattr(n, "view", None), "id", None) == node_id:
                target_node = n
                break
        if target_node is not None:
            try:
                target_node.set_property("note_text", new_text, push_undo=False)
            except Exception:
                target_node.model.set_property("note_text", new_text)
            self._mark_dirty_and_schedule_save()

    def _on_note_collapsed_changed(self, node_id: str, collapsed: bool) -> None:
        """Handle note collapse toggle signal from NoteNodeItem."""
        target_node = None
        for n in self.graph.all_nodes():
            if n.id == node_id or getattr(getattr(n, "view", None), "id", None) == node_id:
                target_node = n
                break
        if target_node is not None:
            try:
                target_node.set_property("collapsed", bool(collapsed), push_undo=False)
            except Exception:
                target_node.model.set_property("collapsed", bool(collapsed))
            self._mark_dirty_and_schedule_save()

    def _delete_group_node(self, group_node: BaseNode) -> None:
        """Delete a single GroupBoxNode without affecting contained nodes."""
        if not group_node:
            return
        self.graph.delete_nodes([group_node])
        self._mark_dirty_and_schedule_save()
        self.status_bar.showMessage("Deleted group box.", 3000)

    def _on_add_import_csv(self, pos: Optional[Tuple[float, float]] = None) -> Optional[ImportCsvNode]:
        """Add an Import Files node to the canvas."""
        existing_names = {
            n.name() for n in self.graph.all_nodes()
            if isinstance(n, ImportCsvNode) or getattr(n, "type_", "") == "reporting.nodes.ImportCsvNode"
        }
        node_name = "Import Files"
        idx = 2
        while node_name in existing_names:
            node_name = f"Import Files {idx}"
            idx += 1

        if not isinstance(pos, (list, tuple)) or len(pos) < 2:
            try:
                viewer = self.graph.viewer()
                # Compute scene position corresponding to top-middle of the visible canvas viewport
                vp = viewer.viewport()
                vp_w = vp.width() if vp else viewer.width()
                top_middle_viewport = QPoint(vp_w // 2, 70)
                scene_pt = viewer.mapToScene(top_middle_viewport)
                node_pos = [float(scene_pt.x()), float(scene_pt.y())]
            except Exception:
                sc = self.graph.viewer().scene_center()
                cx = float(sc[0]) if isinstance(sc, (list, tuple)) else float(sc.x())
                cy = float(sc[1]) if isinstance(sc, (list, tuple)) else float(sc.y())
                node_pos = [cx, cy - 250.0]
        else:
            node_pos = [pos[0], pos[1]]

        inode: ImportCsvNode = self.graph.create_node(
            "reporting.nodes.ImportCsvNode",
            name=node_name,
            pos=node_pos,
        )
        self._node_positions[node_name] = (node_pos[0], node_pos[1])
        accepted = self._show_import_csv_dialog(inode)
        if not accepted:
            self.graph.delete_node(inode)
            self._node_positions.pop(node_name, None)
            return None

        # Retrieve live node after topology sync
        live_inode = next(
            (
                n for n in self.graph.all_nodes()
                if (isinstance(n, ImportCsvNode) or getattr(n, "type_", "") == "reporting.nodes.ImportCsvNode")
                and n.name() == node_name
            ),
            None,
        )
        return live_inode or inode

    def _show_import_csv_dialog(self, node: ImportCsvNode) -> bool:
        """Show configuration dialog for ImportCsvNode."""
        current_imports = node.get_imports()
        wb_dataset = ""
        if self.flow_controller and getattr(self.flow_controller, "repo", None):
            wb_dataset = self.flow_controller.repo.get_workbench_dataset()
        elif self.app_controller and getattr(self.app_controller, "repo", None):
            wb_dataset = self.app_controller.repo.get_workbench_dataset()

        dialog = ImportCsvDialog(
            initial_imports=current_imports,
            workbench_dataset=wb_dataset,
            report_folder=self.report.folder_path if self.report else None,
            parent=self,
        )
        if dialog.exec() == QDialog.Accepted:
            new_imports = dialog.get_imports()
            node.set_imports(new_imports)
            self._sync_graph_topology()
            self.status_bar.showMessage("Updated file import configuration.", 3000)
            return True
        return False

    def _collect_csv_import_data(self) -> List[dict]:
        """Collect all CSV import definitions from canvas nodes."""
        data = []
        for node in self.graph.all_nodes():
            if isinstance(node, ImportCsvNode) or getattr(node, "type_", "") == "reporting.nodes.ImportCsvNode":
                data.append({
                    "node_name": node.name(),
                    "items": node.get_imports(),
                })
        return data

    def _sync_graph_topology(self, additional_query: Optional[str] = None) -> None:
        """Reconcile and synchronize the graph topology for all active query nodes on the canvas."""
        self._sync_query_files_and_parameters()
        # Find all active query names currently on the canvas
        active_query_names: List[str] = []
        for node in self.graph.all_nodes():
            if isinstance(node, QueryNode) or getattr(node, "type_", "") == "reporting.nodes.QueryNode":
                qname = node.get_property("query_name") or node.name()
                if qname and qname not in active_query_names:
                    active_query_names.append(qname)

        if additional_query and additional_query not in active_query_names:
            active_query_names.append(additional_query)

        active_queries = [self._get_working_query(name) for name in active_query_names if self._get_working_query(name)]
        csv_imports = self._collect_csv_import_data()

        # Reconstruct graph according to Process Flow Graph Logic
        self._node_positions = ProcessFlowGraphBuilder.rebuild_graph(
            self.graph,
            active_queries,
            self._node_positions,
            self.show_full_table_names,
            self.flow_controller.get_csv_filenames(),
            import_csv_data=csv_imports,
        )

        # Refresh parameter overlay for active queries in the flow
        self._refresh_parameter_overlay()

        if hasattr(self, "execution_tab"):
            self.execution_tab.sync_canvas_nodes()

    def add_query_to_canvas(self, query_name: str, pos: Optional[tuple] = None) -> Optional[QueryNode]:
        """Add a query to the canvas and recalculate the process flow graph topology."""
        qinfo = self._get_working_query(query_name)
        if not qinfo:
            logger.warning(f"Query {query_name} not found in report.")
            return None

        if not qinfo.is_parsed:
            qinfo.ensure_parsed()
            if qinfo.output_csv_tables:
                self.flow_controller.set_csv_filename(qinfo.name, ", ".join(qinfo.output_csv_tables))

        # Check if already on canvas
        for node in self.graph.all_nodes():
            if (isinstance(node, QueryNode) or getattr(node, "type_", "") == "reporting.nodes.QueryNode"):
                existing_name = node.get_property("query_name") or node.name()
                if existing_name == query_name:
                    if pos is not None:
                        node.set_pos(pos[0], pos[1])
                        self._node_positions[query_name] = (pos[0], pos[1])
                    return node

        if pos is None:
            all_nodes = self.graph.all_nodes()
            if all_nodes:
                max_x = max((n.pos()[0] for n in all_nodes), default=0.0)
                min_y = min((n.pos()[1] for n in all_nodes), default=0.0)
                pos = (max_x + 750.0, min_y)
            else:
                pos = (0.0, 0.0)

        self._node_positions[query_name] = (pos[0], pos[1])
        self._sync_graph_topology(additional_query=query_name)

        # Return the created query node
        for node in self.graph.all_nodes():
            if (isinstance(node, QueryNode) or getattr(node, "type_", "") == "reporting.nodes.QueryNode"):
                if (node.get_property("query_name") or node.name()) == query_name:
                    return node
        return None

    def _handle_empty_space_port_drop(self, source_node: BaseNode, port_name: str, drop_x: float, drop_y: float) -> None:
        """Handle dragging a connector noodle and releasing it onto empty canvas space."""
        # 1. QueryNode run_out -> Add Query dialog, create query at drop pos, wire run_out to new query run_in
        if isinstance(source_node, QueryNode) or getattr(source_node, "type_", "") == "reporting.nodes.QueryNode":
            if port_name == "run_out":
                name, ok = QInputDialog.getText(
                    self,
                    "Add Query",
                    "Enter new query name (without .sql extension):",
                )
                if ok and name.strip():
                    query_name = name.strip()
                    if self.app_controller:
                        self.app_controller.add_query(query_name)
                        self.report = self.app_controller.active_report or self.report
                        self._refresh_left_queries()
                    new_qnode = self.add_query_to_canvas(query_name, pos=(drop_x, drop_y))
                    if new_qnode:
                        # Re-fetch source node after topology sync
                        src = next((n for n in self.graph.all_nodes() if n.name() == source_node.name()), None)
                        if src and src.get_output("run_out") and new_qnode.get_input("run_in"):
                            try:
                                src.get_output("run_out").connect_to(new_qnode.get_input("run_in"))
                            except Exception as e:
                                logger.debug(f"Could not connect run_out to run_in: {e}")
                return

            # 2. QueryNode run_in -> Import csv configuration dialog, create ImportCsvNode at drop pos, wire to run_in
            elif port_name == "run_in":
                orig_node_name = source_node.name()
                inode = self._on_add_import_csv(pos=(drop_x, drop_y))
                if inode:
                    # Update SQL of the downstream query node to include queries for created tables
                    qinfo = self.report.get_query(orig_node_name)
                    if qinfo and qinfo.file_path and qinfo.file_path.exists():
                        existing_sql = qinfo.file_path.read_text(encoding="utf-8")
                        new_snippets = []
                        for item in inode.get_imports():
                            tbl = item.get("output_table", "").strip()
                            if tbl and tbl not in existing_sql:
                                snippet = f"# imported csv {tbl}\nselect * from `{tbl}`;"
                                new_snippets.append(snippet)
                        if new_snippets:
                            separator = "\n\n" if existing_sql.strip() else ""
                            updated_sql = existing_sql.rstrip() + separator + "\n\n".join(new_snippets) + "\n"
                            qinfo.file_path.write_text(updated_sql, encoding="utf-8")
                            if self.app_controller:
                                self.app_controller.scan()
                                self.report = self.app_controller.active_report or self.report
                            self._sync_graph_topology()

                    src = next((n for n in self.graph.all_nodes() if n.name() == orig_node_name), None)
                    live_inode = next(
                        (
                            n for n in self.graph.all_nodes()
                            if (isinstance(n, ImportCsvNode) or getattr(n, "type_", "") == "reporting.nodes.ImportCsvNode")
                            and n.name() == inode.name()
                        ),
                        inode,
                    )
                    if src and live_inode and live_inode.get_output("run_out") and src.get_input("run_in"):
                        try:
                            live_inode.get_output("run_out").connect_to(src.get_input("run_in"))
                        except Exception as e:
                            logger.debug(f"Could not connect import run_out to query run_in: {e}")
                return

        # 3. Output Table TableBoxNode out_tables -> create output-csv query node
        if isinstance(source_node, TableBoxNode) or getattr(source_node, "type_", "") == "reporting.nodes.TableBoxNode":
            box_type = source_node.get_property("box_type") or getattr(getattr(source_node, "view", None), "table_box_type", "")
            if port_name == "out_tables" and box_type == "Output Tables":
                raw_tables = getattr(source_node, "raw_tables", [])
                if not raw_tables:
                    # Try from property
                    raw_json = source_node.get_property("raw_tables_json") or "[]"
                    try:
                        raw_tables = json.loads(raw_json)
                    except Exception:
                        raw_tables = []

                if not raw_tables:
                    return

                selected_tables: List[str] = []
                if len(raw_tables) > 1:
                    dlg = SelectOutputTablesDialog(raw_tables, self)
                    if dlg.exec() != QDialog.Accepted:
                        return
                    selected_tables = dlg.get_selected_tables()
                    if not selected_tables:
                        return
                else:
                    selected_tables = [raw_tables[0]]

                # Create query node(s) for the selected table(s)
                created_nodes: List[QueryNode] = []
                curr_y = drop_y
                for idx, tbl in enumerate(selected_tables):
                    clean_tbl_name = tbl.split(".")[-1] if "." in tbl else tbl
                    # Determine base query name
                    if len(raw_tables) > 1:
                        target_name = f"output-csv-{clean_tbl_name}"
                    else:
                        target_name = "output-csv"

                    # Ensure unique query name across report
                    existing_qnames = {q.name for q in self.report.queries}
                    final_qname = target_name
                    c = 1
                    while final_qname in existing_qnames:
                        c += 1
                        final_qname = f"{target_name}-{c:02d}"

                    template_sql = (
                        "# Ouput table to csv\n"
                        "select * \n"
                        f"from `{tbl}`\n"
                        ";\n"
                    )

                    if self.app_controller:
                        self.app_controller.add_query(final_qname, template_sql=template_sql)
                        self.report = self.app_controller.active_report or self.report
                        self._refresh_left_queries()

                    qnode = self.add_query_to_canvas(final_qname, pos=(drop_x, curr_y))
                    if qnode:
                        created_nodes.append(qnode)
                    curr_y += 180.0
                return

    def _on_report_updated_from_controller(self, new_report: Optional[Report]) -> None:
        """Handle disk modifications detected by the application controller/file watcher."""
        if getattr(self, "_is_renaming_query", False) or getattr(self, "_switching_flow", False):
            return
        if not getattr(self, "_has_active_report", True) or not new_report or new_report.name != self.report.name:
            return

        self._suppress_dirty = True
        try:
            self.report = new_report
            self.flow_controller.report = new_report
            self._refresh_right_queries()
            self._refresh_left_reports_tree()
            self._sync_query_files_and_parameters()
        finally:
            self._suppress_dirty = False

    def _on_controller_reports_updated(self, _report_names: list) -> None:
        if getattr(self, "_switching_flow", False):
            return
        self._refresh_left_reports_tree()

    def _on_controller_flows_updated(self, _flow_names: list) -> None:
        if getattr(self, "_switching_flow", False):
            return
        self._refresh_left_reports_tree()

    def _on_controller_queries_updated(self, _query_names: list) -> None:
        if getattr(self, "_switching_flow", False):
            return
        self._refresh_right_queries()

    def _on_controller_status_changed(self, msg: str) -> None:
        if hasattr(self, "status_bar") and msg:
            self.status_bar.showMessage(msg, 4000)

    def _check_workbench_dataset(self) -> None:
        """Prompt user for Workbench Dataset if not yet set."""
        if not self.isVisible() or not self.app_controller or not getattr(self.app_controller, "repo", None):
            return
        current_wb = self.app_controller.repo.get_workbench_dataset()
        if not current_wb:
            default_val = SettingsDialog.DEFAULT_WORKBENCH_DATASET
            val, ok = QInputDialog.getText(
                self,
                "Workbench Dataset",
                "Please enter your team workbench dataset address:",
                text=default_val,
            )
            if ok and val.strip():
                clean_wb = val.strip()
                self.app_controller.repo.set_workbench_dataset(clean_wb)
                if "." in clean_wb:
                    import os

                    new_proj = clean_wb.split(".")[0].strip()
                    if new_proj:
                        os.environ["GOOGLE_CLOUD_PROJECT"] = new_proj
                        prewarm_bigquery_async(project_id=new_proj, include_pandas=True)

    def _on_tree_process_flow_selected(self, report_key: str, flow_name: str) -> None:
        """Load the selected process flow from the left tree into the center canvas."""
        self.switch_to_process_flow(report_key, flow_name)

    def switch_to_process_flow(self, report_key: str, flow_name: str, force: bool = False) -> bool:
        """Switch the active report and process flow displayed in the center canvas."""
        if not self.app_controller:
            return False

        target_report = (
            self.app_controller.reports_by_key.get(report_key)
            or self.app_controller.reports_by_name.get(report_key)
        )
        if not target_report:
            return False

        cur_key = self._get_active_report_key()
        if (
            not force
            and getattr(self, "_has_active_report", True)
            and (cur_key == report_key or (self.report and self.report.folder_path == target_report.folder_path))
            and self.flow_controller
            and self.flow_controller.flow_name == flow_name
        ):
            self.left_panel.set_active_selection(report_key, flow_name, report_title=target_report.name)
            return True

        if not force and hasattr(self, "execution_tab") and self.execution_tab.is_running():
            QMessageBox.information(
                self,
                "Execution In Progress",
                "A process flow is currently running. Please wait for it to finish or cancel it before switching flows.",
            )
            self.left_panel.set_active_selection(cur_key, self.flow_controller.flow_name, report_title=self.report.name)
            return False

        # Prompt if the built-in SQL editor has unsaved edits before switching flows
        if not force and not self._prompt_unsaved_sql_panel_changes():
            self.left_panel.set_active_selection(cur_key, self.flow_controller.flow_name, report_title=self.report.name)
            return False

        # Save or prompt if there are unsaved changes on the current flow
        if not force and self._is_dirty and getattr(self, "_has_active_report", True):
            if self.auto_save_enabled:
                try:
                    self._on_save(show_popup=False)
                except Exception as e:
                    logger.warning(f"Auto-save before switching flow failed: {e}")
            else:
                msg_box = QMessageBox(self)
                msg_box.setWindowTitle("Unsaved Changes")
                msg_box.setText(f"Process flow '{self.flow_controller.flow_name}' has unsaved changes.")
                msg_box.setInformativeText("Do you want to save your changes before switching?")
                msg_box.setStandardButtons(QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel)
                msg_box.setDefaultButton(QMessageBox.Save)
                reply = msg_box.exec()
                if reply == QMessageBox.Save:
                    try:
                        self._on_save(show_popup=False)
                    except Exception as e:
                        QMessageBox.critical(self, "Save Error", f"Failed to save process flow: {e}")
                        self.left_panel.set_active_selection(cur_key, self.flow_controller.flow_name, report_title=self.report.name)
                        return False
                elif reply == QMessageBox.Cancel:
                    self.left_panel.set_active_selection(cur_key, self.flow_controller.flow_name, report_title=self.report.name)
                    return False

        self._switching_flow = True
        try:
            self.app_controller.select_report(report_key, preserve_flow=True)
            self.app_controller.select_process_flow(flow_name)
            self.report = self.app_controller.active_report or target_report
            self._has_active_report = self.report is not None

            flow_info = self.report.get_process_flow(flow_name) if self.report else None
            repo = self.app_controller.repo
            self.flow_controller = ProcessFlowController(
                report=self.report,
                flow_info=flow_info,
                flow_name=flow_name,
                repo=repo,
                parent=self,
            )

            self._pending_query_renames.clear()
            self._node_positions = self.flow_controller.get_node_positions()
            self.show_full_table_names = self.flow_controller.get_show_full_table_names()
            if hasattr(self, "action_full_table_names"):
                self.action_full_table_names.setChecked(self.show_full_table_names)

            # Clear canvas safely before loading new flow
            all_existing = list(self.graph.all_nodes())
            if all_existing:
                self.graph.delete_nodes(all_existing)
            try:
                self.graph.clear_session()
            except Exception:
                pass

            if hasattr(self, "execution_tab"):
                self.execution_tab.hide()

            self._load_initial_graph()
            self._sql_panel_query_name = None
            self._sql_panel_table_box_id = None
            self._record_sql_panel_disk_state(None, "")
            if hasattr(self, "sql_editor_panel"):
                self.sql_editor_panel.clear_query()
            self._refresh_right_queries()
            self._refresh_left_reports_tree()
            self._update_run_button_state()
            self._update_dirty_ui()
            if hasattr(self, "status_bar"):
                self.status_bar.showMessage(f"Opened {self.report.name} / {flow_name}", 3000)
            return True
        finally:
            self._switching_flow = False

    def _on_add_report(self) -> None:
        if not self.app_controller:
            return
        working_dirs = self.app_controller.get_working_directories()
        aliases = [d.get("alias", "Default") for d in working_dirs if d.get("alias")]
        if not aliases:
            aliases = ["Default"]

        dialog = AddReportDialog(directory_aliases=aliases, parent=self)
        if dialog.exec() == QDialog.Accepted:
            rep_name = dialog.get_report_name()
            selected_alias = dialog.get_directory_alias()
            if rep_name:
                rep = self.app_controller.add_report(rep_name, directory_alias=selected_alias)
                if rep:
                    new_key = next(
                        (k for k, r in self.app_controller.reports_by_key.items() if r.folder_path == rep.folder_path),
                        rep.name,
                    )
                    target_flow = rep.process_flows[0].name if rep.process_flows else self.app_controller.DEFAULT_PROCESS_FLOW_NAME
                    self.switch_to_process_flow(new_key, target_flow, force=not getattr(self, "_has_active_report", True))
                    self.status_bar.showMessage(f"Report '{rep.name}' created in [{selected_alias}].", 3000)

    def _on_pinned_reports_changed(self, pinned_list: List[str]) -> None:
        """Persist pinned report keys to settings repository."""
        if self.app_controller and self.app_controller.repo:
            self.app_controller.repo.set_setting("pinned_reports", json.dumps(list(pinned_list)))

    def _on_rename_report(self, report_key: str) -> None:
        if not self.app_controller:
            return
        rep = self.app_controller.reports_by_key.get(report_key) or self.app_controller.reports_by_name.get(report_key)
        if not rep:
            return
        old_rep_name = rep.name
        new_name, ok = QInputDialog.getText(
            self,
            "Rename Report",
            "Enter new report name:",
            text=rep.name,
        )
        if ok and new_name.strip() and new_name.strip() != rep.name:
            clean_new = new_name.strip()
            was_active = getattr(self, "_has_active_report", True) and self.report and self.report.folder_path == rep.folder_path
            cur_flow = self.flow_controller.flow_name if self.flow_controller else None
            if was_active and self._is_dirty:
                try:
                    self._on_save(show_popup=False)
                except Exception:
                    pass

            self._switching_flow = True
            try:
                success = self.app_controller.rename_report(report_key, clean_new)
                if success:
                    if hasattr(self, "left_panel") and self.left_panel.is_report_pinned(report_key):
                        new_key = next(
                            (k for k, r in self.app_controller.reports_by_key.items() if r.name == clean_new),
                            clean_new,
                        )
                        updated_pins = [
                            new_key if (p == report_key or p == old_rep_name) else p
                            for p in self.left_panel.get_pinned_reports()
                        ]
                        self.left_panel.set_pinned_reports(updated_pins)
                        self._on_pinned_reports_changed(updated_pins)
                    if was_active and self.app_controller.active_report:
                        self.report = self.app_controller.active_report
                        self.flow_controller.report = self.report
                        if cur_flow:
                            pf = self.report.get_process_flow(cur_flow)
                            if pf:
                                self.flow_controller.file_path = pf.file_path
                                self.app_controller.select_process_flow(cur_flow)
                        self._update_dirty_ui()
                    self._refresh_left_reports_tree()
                    self._refresh_right_queries()
                    self.status_bar.showMessage(f"Report renamed to '{clean_new}'.", 3000)
                else:
                    QMessageBox.warning(self, "Rename Failed", f"Could not rename report to '{clean_new}'.")
            finally:
                self._switching_flow = False

    def _on_remove_report(self, report_key: str) -> None:
        if not self.app_controller:
            return
        rep = self.app_controller.reports_by_key.get(report_key) or self.app_controller.reports_by_name.get(report_key)
        if not rep:
            return
        old_rep_name = rep.name
        confirm = QMessageBox.question(
            self,
            "Confirm Remove Report",
            f"Are you sure you want to remove report '{rep.name}' and all its files?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if confirm != QMessageBox.Yes:
            return

        was_active = getattr(self, "_has_active_report", True) and self.report and self.report.folder_path == rep.folder_path
        self._switching_flow = True
        try:
            self.app_controller.remove_report(report_key)
            if hasattr(self, "left_panel") and self.left_panel.is_report_pinned(report_key):
                updated_pins = [
                    p for p in self.left_panel.get_pinned_reports()
                    if p != report_key and p != old_rep_name
                ]
                self.left_panel.set_pinned_reports(updated_pins)
                self._on_pinned_reports_changed(updated_pins)
            if was_active:
                next_rep = self.app_controller.active_report
                if next_rep:
                    next_key = next(
                        (k for k, r in self.app_controller.reports_by_key.items() if r.folder_path == next_rep.folder_path),
                        next_rep.name,
                    )
                    next_flow = self.app_controller.active_flow_name or (
                        next_rep.process_flows[0].name if next_rep.process_flows else self.app_controller.DEFAULT_PROCESS_FLOW_NAME
                    )
                    self._switching_flow = False
                    self.switch_to_process_flow(next_key, next_flow, force=True)
                else:
                    self._has_active_report = False
                    self.report = Report(name="No Report Selected", folder_path=Path.cwd())
                    all_existing = list(self.graph.all_nodes())
                    if all_existing:
                        self.graph.delete_nodes(all_existing)
                    try:
                        self.graph.clear_session()
                    except Exception:
                        pass
                    self._is_dirty = False
                    self._update_dirty_ui()
                    self._refresh_left_reports_tree()
                    self._refresh_right_queries()
            else:
                self._refresh_left_reports_tree()
            self.status_bar.showMessage(f"Report '{rep.name}' removed.", 3000)
        finally:
            self._switching_flow = False

    def _on_add_process_flow(self, report_key: str) -> None:
        if not self.app_controller:
            return
        target_report = (
            self.app_controller.reports_by_key.get(report_key)
            or self.app_controller.reports_by_name.get(report_key)
        )
        if not target_report:
            return

        existing_flows = [f.name for f in target_report.process_flows]
        default_name = f"Process-{len(target_report.process_flows) + 1:02d}"
        dlg = NewProcessFlowDialog(default_name, existing_flows, self)
        if dlg.exec() != QDialog.Accepted:
            return

        flow_name = dlg.get_flow_name()
        if not flow_name:
            return
        source_flow = dlg.get_source_flow()

        prev_active_report = self.app_controller.active_report
        self._switching_flow = True
        try:
            self.app_controller.select_report(report_key, preserve_flow=True)
            flow_info = self.app_controller.add_process_flow(flow_name, source_flow_name=source_flow)
            if not flow_info:
                # Restore previous active report if creation failed
                if prev_active_report:
                    prev_key = self._get_active_report_key()
                    if prev_key:
                        self.app_controller.select_report(prev_key, preserve_flow=True)
                return
        finally:
            self._switching_flow = False

        self.switch_to_process_flow(report_key, flow_name)
        self.status_bar.showMessage(f"Process flow '{flow_name}' created.", 3000)

    def _on_rename_process_flow(self, report_key: str, old_flow_name: str) -> None:
        if not self.app_controller:
            return
        target_report = (
            self.app_controller.reports_by_key.get(report_key)
            or self.app_controller.reports_by_name.get(report_key)
        )
        if not target_report:
            return

        new_name, ok = QInputDialog.getText(
            self,
            "Rename Process Flow",
            "Enter new process flow name:",
            text=old_flow_name,
        )
        if not ok or not new_name.strip() or new_name.strip() == old_flow_name:
            return
        clean_new = new_name.strip()

        is_cur_flow = (
            getattr(self, "_has_active_report", True)
            and self.report
            and self.report.folder_path == target_report.folder_path
            and self.flow_controller
            and self.flow_controller.flow_name == old_flow_name
        )
        if is_cur_flow and self._is_dirty:
            try:
                self._on_save(show_popup=False)
            except Exception:
                pass

        cur_active_key = self._get_active_report_key()
        cur_active_flow = self.flow_controller.flow_name if self.flow_controller else None

        self._switching_flow = True
        try:
            self.app_controller.select_report(report_key, preserve_flow=True)
            success = self.app_controller.rename_process_flow(old_flow_name, clean_new)
            if success:
                if is_cur_flow:
                    updated_rep = self.app_controller.active_report or self.report
                    self.report = updated_rep
                    self.flow_controller.report = updated_rep
                    self.flow_controller.flow_name = clean_new
                    pf = updated_rep.get_process_flow(clean_new)
                    if pf:
                        self.flow_controller.file_path = pf.file_path
                    self._update_dirty_ui()
                elif cur_active_key:
                    self.app_controller.select_report(cur_active_key, preserve_flow=True)
                    if cur_active_flow:
                        self.app_controller.select_process_flow(cur_active_flow)
                self._refresh_left_reports_tree()
                self.status_bar.showMessage(f"Process flow renamed to '{clean_new}'.", 3000)
            else:
                if cur_active_key and not is_cur_flow:
                    self.app_controller.select_report(cur_active_key, preserve_flow=True)
                QMessageBox.warning(self, "Rename Failed", f"Could not rename process flow to '{clean_new}'.")
        finally:
            self._switching_flow = False

    def _on_remove_process_flow(self, report_key: str, flow_name: str) -> None:
        if not self.app_controller:
            return
        target_report = (
            self.app_controller.reports_by_key.get(report_key)
            or self.app_controller.reports_by_name.get(report_key)
        )
        if not target_report:
            return

        confirm = QMessageBox.question(
            self,
            "Confirm Remove Process Flow",
            f"Are you sure you want to remove process flow '{flow_name}'?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if confirm != QMessageBox.Yes:
            return

        is_cur_flow = (
            getattr(self, "_has_active_report", True)
            and self.report
            and self.report.folder_path == target_report.folder_path
            and self.flow_controller
            and self.flow_controller.flow_name == flow_name
        )
        cur_active_key = self._get_active_report_key()
        cur_active_flow = self.flow_controller.flow_name if self.flow_controller else None

        self._switching_flow = True
        try:
            self.app_controller.select_report(report_key, preserve_flow=True)
            success = self.app_controller.remove_process_flow(flow_name)
            if success:
                if is_cur_flow:
                    updated_rep = self.app_controller.active_report
                    next_flow = self.app_controller.active_flow_name or (
                        updated_rep.process_flows[0].name if updated_rep and updated_rep.process_flows else self.app_controller.DEFAULT_PROCESS_FLOW_NAME
                    )
                    self._switching_flow = False
                    self.switch_to_process_flow(report_key, next_flow, force=True)
                else:
                    if cur_active_key:
                        self.app_controller.select_report(cur_active_key, preserve_flow=True)
                        if cur_active_flow:
                            self.app_controller.select_process_flow(cur_active_flow)
                    self._refresh_left_reports_tree()
                self.status_bar.showMessage(f"Process flow '{flow_name}' removed.", 3000)
        finally:
            self._switching_flow = False

    def _get_active_bq_project_id(self) -> Optional[str]:
        """Resolve configured GCP project ID from Workbench Dataset or environment."""
        import os

        if self.app_controller and getattr(self.app_controller, "repo", None):
            try:
                wb = self.app_controller.repo.get_workbench_dataset().strip()
                if wb and "." in wb:
                    proj = wb.split(".")[0].strip()
                    if proj:
                        return proj
            except Exception:
                pass
        env_proj = os.environ.get("GOOGLE_CLOUD_PROJECT", "").strip()
        return env_proj or None

    def _on_reconnect_bigquery(self) -> None:
        """Reset BigQuery session/credentials and verify bigquery.jobs.create access."""
        if hasattr(self, "status_bar"):
            self.status_bar.showMessage(
                "Reconnecting BigQuery session & checking bigquery.jobs.create access...",
                5000,
            )
        reconnect_bigquery_async(project_id=self._get_active_bq_project_id(), force_refresh=True)

    def _apply_bigquery_status(
        self,
        status: BigQueryConnectionStatus,
        announce: bool = True,
    ) -> None:
        """Update sidebar BigQuery status indicator and optionally show status bar feedback."""
        if hasattr(self, "left_panel") and hasattr(self.left_panel, "set_bigquery_status"):
            self.left_panel.set_bigquery_status(
                status.state,
                status.project_id,
                status.message,
                status.detail,
            )
        if announce and hasattr(self, "status_bar"):
            if status.state == "ready" and status.message:
                self.status_bar.showMessage(f"✓ {status.message}", 4000)
            elif status.state in ("denied", "auth_error", "error") and status.message:
                self.status_bar.showMessage(f"⚠ {status.message}", 6000)

    def _on_auth_login(self) -> None:
        """Run 'gcloud auth application-default login' in a terminal."""
        from reporting_app.utils.terminal import launch_in_terminal
        self.status_bar.showMessage("Opening terminal for gcloud authentication...", 3000)
        success = launch_in_terminal("gcloud auth application-default login", title="Google Cloud Authentication")
        if success:
            invalidate_bigquery_clients()
        else:
            QMessageBox.warning(
                self,
                "Authentication Error",
                "Could not launch terminal automatically.\nPlease run 'gcloud auth application-default login' manually in a terminal.",
            )

    def _on_open_settings(self) -> None:
        """Open application Settings dialog and apply updated configuration."""
        if not self.app_controller:
            return
        old_wb = self.app_controller.repo.get_workbench_dataset()
        dialog = SettingsDialog(
            working_directories=self.app_controller.get_working_directories(),
            auto_scan=self.app_controller.get_auto_scan(),
            workbench_dataset=old_wb,
            log_database_path=self.app_controller.get_log_database_path(),
            preview_row_limit=self.app_controller.get_preview_row_limit(),
            parent=self,
        )
        if dialog.exec() == SettingsDialog.Accepted:
            new_dirs = dialog.get_working_directories()
            new_auto_scan = dialog.get_auto_scan()
            new_wb = dialog.get_workbench_dataset()
            new_log_db = dialog.get_log_database_path()
            new_preview_limit = dialog.get_preview_row_limit()

            self.app_controller.set_auto_scan(new_auto_scan)
            self.app_controller.repo.set_workbench_dataset(new_wb)
            old_proj = old_wb.split(".")[0].strip() if "." in (old_wb or "") else ""
            new_proj = new_wb.split(".")[0].strip() if "." in (new_wb or "") else ""
            if new_proj and new_proj != old_proj:
                import os

                os.environ["GOOGLE_CLOUD_PROJECT"] = new_proj
                invalidate_bigquery_clients()
                prewarm_bigquery_async(project_id=new_proj, include_pandas=True)
            self.app_controller.set_preview_row_limit(new_preview_limit)
            if new_log_db and new_log_db != self.app_controller.get_log_database_path():
                self.app_controller.set_log_database_path(new_log_db)
            if hasattr(self, "left_panel"):
                self.left_panel.set_sync_visible(not new_auto_scan)

            if new_dirs != self.app_controller.get_working_directories():
                self.app_controller.set_working_directories(new_dirs)
                next_rep = self.app_controller.active_report
                if next_rep:
                    next_key = next(
                        (k for k, r in self.app_controller.reports_by_key.items() if r.folder_path == next_rep.folder_path),
                        next_rep.name,
                    )
                    next_flow = self.app_controller.active_flow_name or (
                        next_rep.process_flows[0].name if next_rep.process_flows else self.app_controller.DEFAULT_PROCESS_FLOW_NAME
                    )
                    self.switch_to_process_flow(next_key, next_flow, force=True)

    def _on_manual_sync(self) -> None:
        """Trigger a manual directory scan when auto-scan is disabled."""
        if self.app_controller:
            self.app_controller.scan()
            self.report = self.app_controller.active_report or self.report
            self._refresh_left_reports_tree()
            self._refresh_right_queries()

    def _on_run_standalone_query(self, query_name: str) -> None:
        """Open Run Query dialog and execute an individual query outside the canvas flow."""
        if not query_name or not self.app_controller or not getattr(self, "_has_active_report", True):
            return

        if not self._prompt_unsaved_sql_before_run():
            return

        qinfo = self.app_controller.get_query_info(query_name, ensure_parsed=True)
        if not qinfo:
            return

        saved_defaults = self.app_controller.repo.get_all_defaults_for_scope("query", query_name)
        dialog = QueryRunDialog(
            query_info=qinfo,
            initial_defaults=saved_defaults,
            parent=self,
        )
        if dialog.exec() == QueryRunDialog.Accepted:
            values = dialog.get_parameter_values()
            for param, val in values.items():
                self.app_controller.repo.set_parameter_default("query", query_name, param, val)

            active_report = self.report
            if not active_report:
                return

            outputs_dir = active_report.folder_path / "outputs"
            outputs_dir.mkdir(parents=True, exist_ok=True)

            self.status_bar.showMessage(f"Running '{query_name}' in BigQuery...")
            QtWidgets.QApplication.processEvents()

            import uuid
            from datetime import datetime, timezone
            run_id = str(uuid.uuid4())
            start_ts = datetime.now(timezone.utc).isoformat()
            t0 = datetime.now(timezone.utc)
            repo = self.app_controller.repo

            try:
                preview_limit = self._get_preview_row_limit()
                standalone_kwargs: Dict[str, Any] = {
                    "sql_script_path": qinfo.file_path,
                    "report_name": active_report.name,
                    "outputs_dir": outputs_dir,
                    "parameters": values,
                }
                if preview_limit > 0:
                    standalone_kwargs["preview_row_limit"] = preview_limit
                res = run_bigquery_script(**standalone_kwargs)
                if hasattr(self, "result_preview_cache") and (res.get("preview_entries") or []):
                    cached_keys: List[str] = []
                    for entry_dict in res.get("preview_entries") or []:
                        try:
                            pdata = ResultPreviewData.from_dict(entry_dict)
                            self.result_preview_cache.put(pdata)
                            cached_keys.append(pdata.key)
                        except Exception as prev_err:
                            logger.debug(f"Failed to cache standalone query preview: {prev_err}")
                    if cached_keys:
                        self._on_previews_cached(cached_keys)
                msgs = []
                if res.get("has_output_tables"):
                    tbls = ", ".join(res.get("output_tables", []))
                    rc = res.get("row_count")
                    rc_str = f" ({rc:,} rows)" if rc is not None else ""
                    msgs.append(f"Created/updated table(s){rc_str}:\n{tbls}")
                if res.get("is_export"):
                    details = res.get("export_details", [])
                    if len(details) == 1:
                        d = details[0]
                        msgs.append(f"Exported '{d['filename']}' ({d['row_count']:,} rows)")
                    elif len(details) > 1:
                        lines = [f"Exported {len(details)} tables:"]
                        for d in details:
                            lines.append(f"* {d['filename']} ({d['row_count']:,} rows)")
                        msgs.append("\n".join(lines))
                    else:
                        msgs.append(f"Exported {res.get('row_count', 0):,} rows to:\n{res.get('output_file')}")
                if not msgs:
                    msgs.append("Query executed in BigQuery successfully.")

                if repo:
                    t1 = datetime.now(timezone.utc)
                    wall_node_dur = (t1 - t0).total_seconds()
                    repo.record_execution_log({
                        "run_id": run_id,
                        "flow_start_time": start_ts,
                        "node_start_time": start_ts,
                        "node_end_time": t1.isoformat(),
                        "duration_seconds": max(float(res.get("duration_seconds", 0.0) or 0.0), wall_node_dur),
                        "bq_duration_seconds": res.get("bq_duration_seconds"),
                        "report_name": active_report.name,
                        "flow_name": "Standalone",
                        "node_type": "query",
                        "node_name": query_name,
                        "status": "SUCCESS",
                        "submitted_query": res.get("submitted_query"),
                        "output_rows": res.get("row_count"),
                        "total_bytes_processed": res.get("total_bytes_processed"),
                        "total_bytes_billed": res.get("total_bytes_billed"),
                        "slot_millis": res.get("slot_millis"),
                        "cache_hit": res.get("cache_hit"),
                        "export_details_json": res.get("export_details", []),
                    })

                msg = f"Query '{query_name}' completed successfully!\n\n" + "\n\n".join(msgs)
                self.status_bar.showMessage(f"Query '{query_name}' completed.", 5000)
                QMessageBox.information(self, "Query Completed", msg)
            except Exception as e:
                if repo:
                    t1 = datetime.now(timezone.utc)
                    repo.record_execution_log({
                        "run_id": run_id,
                        "flow_start_time": start_ts,
                        "node_start_time": start_ts,
                        "node_end_time": t1.isoformat(),
                        "duration_seconds": (t1 - t0).total_seconds(),
                        "report_name": active_report.name,
                        "flow_name": "Standalone",
                        "node_type": "query",
                        "node_name": query_name,
                        "status": "FAILED",
                        "error_message": str(e),
                    })
                self.status_bar.showMessage(f"Query '{query_name}' failed.", 5000)
                QMessageBox.critical(
                    self,
                    "Query Execution Error",
                    f"Error in query node: '{query_name}'\n\nFailed to execute query '{query_name}':\n\n{e}\n\nNote: If authentication failed, please run 'gcloud auth application-default login' in terminal.",
                )

    def _on_node_double_clicked(self, node) -> None:
        """Handle double click on query node to open in OS default application, CSV box to edit names, or note to edit text."""
        if isinstance(node, QueryNode) or getattr(node, "type_", "") == "reporting.nodes.QueryNode":
            query_path = node.get_property("query_path")
            if query_path and Path(query_path).exists():
                QDesktopServices.openUrl(QUrl.fromLocalFile(query_path))
            else:
                self._open_query_file(node.name())
        elif isinstance(node, ImportCsvNode) or getattr(node, "type_", "") == "reporting.nodes.ImportCsvNode":
            self._show_import_csv_dialog(node)
        elif isinstance(node, TableBoxNode) or getattr(node, "type_", "") == "reporting.nodes.TableBoxNode":
            btype = node.get_property("box_type") or getattr(getattr(node, "view", None), "table_box_type", "")
            if btype == "Output CSV":
                self._show_csv_rename_dialog(node)
        elif isinstance(node, NoteNode) or getattr(node, "type_", "") == "reporting.nodes.NoteNode":
            if hasattr(node, "view") and hasattr(node.view, "start_note_editing"):
                node.view.start_note_editing()

    def _show_csv_rename_dialog(self, target_node: Optional[TableBoxNode] = None) -> None:
        """Show a dialog with text inputs for output CSVs (scoped to target_node if provided, or all active CSV nodes)."""
        dialog = QDialog(self)
        dialog.setWindowTitle("Output CSV Filenames")
        dialog.resize(480, 320)
        dlg_layout = QVBoxLayout(dialog)

        desc = QLabel(
            "<b>Output CSV Filenames:</b><br>"
            "<i>Files are saved to the report's outputs/ folder:</i>"
        )
        desc.setWordWrap(True)
        dlg_layout.addWidget(desc)

        # If target_node is passed, only show CSVs for that specific Output CSV box; otherwise all active CSV nodes
        if target_node:
            active_csv_nodes = [target_node]
        else:
            active_csv_nodes = [
                n for n in self.graph.all_nodes()
                if (isinstance(n, TableBoxNode) or n.type_ == "reporting.nodes.TableBoxNode")
                and (n.get_property("box_type") == "Output CSV" or getattr(getattr(n, "view", None), "table_box_type", "") == "Output CSV")
            ]

        # Form layout of CSV inputs
        form_widget = QWidget()
        form_layout = QVBoxLayout(form_widget)
        row_edits: List[dict] = []
        row_counter = 1

        for cnode in active_csv_nodes:
            qname = cnode.get_property("query_owner")
            if not qname:
                raw_name = cnode.name()
                qname = raw_name.replace(" [CSV]", "").strip()

            tables = list(cnode.raw_tables) if cnode.raw_tables else [f"{qname}.csv"]
            for idx_in_node, cur_file in enumerate(tables):
                clean_name = Path(cur_file).name
                row = QHBoxLayout()
                lbl = QLabel(f"<b>Query{row_counter:02d}:</b>")
                lbl.setToolTip(f"{qname} (Output #{idx_in_node + 1})")
                ledit = QLineEdit(clean_name)
                row.addWidget(lbl)
                row.addWidget(ledit)
                form_layout.addLayout(row)

                row_edits.append({
                    "cnode": cnode,
                    "qname": qname,
                    "idx_in_node": idx_in_node,
                    "edit": ledit,
                })
                row_counter += 1

        dlg_layout.addWidget(form_widget)

        # Secondary LAN Destination Group Box
        lan_group = QGroupBox("Secondary LAN Destination (Optional)")
        lan_group.setStyleSheet("QGroupBox { font-weight: bold; margin-top: 6px; }")
        lan_layout = QVBoxLayout(lan_group)
        lan_layout.setContentsMargins(10, 10, 10, 10)
        lan_layout.setSpacing(8)

        cur_lan = self.flow_controller.get_lan_output_folder()
        lan_checkbox = QCheckBox("Also copy generated output files to LAN folder")
        lan_checkbox.setChecked(bool(cur_lan))

        lan_path_row = QHBoxLayout()
        lan_edit = QLineEdit(cur_lan)
        lan_edit.setPlaceholderText(r"e.g. \\server\share\reports or /mnt/lan/reports")
        lan_edit.setEnabled(bool(cur_lan))
        lan_browse_btn = QPushButton("Browse...")
        lan_browse_btn.setEnabled(bool(cur_lan))

        def _on_lan_toggled(checked: bool):
            lan_edit.setEnabled(checked)
            lan_browse_btn.setEnabled(checked)

        def _on_browse_lan():
            chosen = QFileDialog.getExistingDirectory(
                dialog,
                "Select Secondary LAN Output Folder",
                lan_edit.text().strip() or str(Path.home()),
            )
            if chosen:
                lan_edit.setText(chosen)

        lan_checkbox.toggled.connect(_on_lan_toggled)
        lan_browse_btn.clicked.connect(_on_browse_lan)

        lan_path_row.addWidget(lan_edit, stretch=1)
        lan_path_row.addWidget(lan_browse_btn)

        lan_layout.addWidget(lan_checkbox)
        lan_layout.addLayout(lan_path_row)
        dlg_layout.addWidget(lan_group)

        dlg_layout.addStretch()

        btn_row = QHBoxLayout()
        save_btn = QPushButton("Update")
        save_btn.setStyleSheet("font-weight: bold; background-color: #2b78e4; color: white;")
        cancel_btn = QPushButton("Cancel")
        btn_row.addStretch()
        btn_row.addWidget(cancel_btn)
        btn_row.addWidget(save_btn)
        dlg_layout.addLayout(btn_row)

        save_btn.clicked.connect(dialog.accept)
        cancel_btn.clicked.connect(dialog.reject)

        if dialog.exec() == QDialog.Accepted:
            # Update secondary LAN output folder for process flow
            new_lan = lan_edit.text().strip() if lan_checkbox.isChecked() else ""
            if new_lan != self.flow_controller.get_lan_output_folder():
                self.flow_controller.set_lan_output_folder(new_lan)
                self._mark_dirty_and_schedule_save()

            node_files_map: Dict[Any, List[str]] = {
                cnode: list(cnode.raw_tables or [f"{cnode.name()}.csv"])
                for cnode in active_csv_nodes
            }

            for item in row_edits:
                new_val = item["edit"].text().strip()
                if not new_val:
                    continue
                new_val = Path(new_val).name
                if not new_val.lower().endswith(".csv"):
                    new_val = f"{new_val}.csv"

                cnode = item["cnode"]
                idx_in_node = item["idx_in_node"]
                qname = item["qname"]

                if idx_in_node < len(node_files_map[cnode]):
                    node_files_map[cnode][idx_in_node] = new_val
                else:
                    node_files_map[cnode].append(new_val)

                # Synchronize comment in query .sql file
                qinfo = self.report.get_query(qname)
                if qinfo and qinfo.file_path and qinfo.file_path.exists():
                    update_query_csv_comment(qinfo.file_path, select_index=idx_in_node, new_filename=new_val)
                    if idx_in_node < len(qinfo.output_csv_tables):
                        qinfo.output_csv_tables[idx_in_node] = new_val

            # Update nodes on canvas and flow controller
            for cnode, new_files in node_files_map.items():
                cnode.setup_as_csv_output(new_files)
                cnode.set_display_mode(self.show_full_table_names)
                qname = cnode.get_property("query_owner") or cnode.name().replace(" [CSV]", "").strip()
                self.flow_controller.set_csv_filename(qname, ", ".join(new_files))

            self.status_bar.showMessage("Updated output CSV filenames.", 3000)

    def _open_query_file(self, query_name: str) -> None:
        """Open query .sql file with default system application."""
        qinfo = self._get_working_query(query_name)
        if qinfo and qinfo.file_path.exists():
            file_str = str(qinfo.file_path.resolve())
            opened = QDesktopServices.openUrl(QUrl.fromLocalFile(file_str))
            if not opened:
                import subprocess
                try:
                    subprocess.Popen(["xdg-open", file_str])
                except Exception as e:
                    logger.warning(f"Failed to open with xdg-open: {e}")

    def _on_copy_selected(self) -> None:
        """Copy selected preview table cells / editor text when focused inside panel, else copy selected canvas nodes."""
        focus_w = QtWidgets.QApplication.focusWidget()
        if focus_w is not None and hasattr(self, "sql_editor_panel") and (
            focus_w is self.sql_editor_panel or self.sql_editor_panel.isAncestorOf(focus_w)
        ):
            if hasattr(focus_w, "copy_selection_to_clipboard"):
                focus_w.copy_selection_to_clipboard(include_headers=False)
                return
            if hasattr(focus_w, "copy"):
                focus_w.copy()
                return

        selected_nodes = self.graph.selected_nodes()
        nodes_to_copy = [
            n for n in selected_nodes
            if isinstance(n, (QueryNode, ImportCsvNode, NoteNode))
            or getattr(n, "type_", "") in (
                "reporting.nodes.QueryNode",
                "reporting.nodes.ImportCsvNode",
                "reporting.nodes.NoteNode",
            )
        ]
        if not nodes_to_copy:
            return

        copied_items: List[Dict[str, Any]] = []
        for n in nodes_to_copy:
            is_query = isinstance(n, QueryNode) or getattr(n, "type_", "") == "reporting.nodes.QueryNode"
            is_note = isinstance(n, NoteNode) or getattr(n, "type_", "") == "reporting.nodes.NoteNode"
            pos = n.pos()
            if is_query:
                qname = n.get_property("query_name") or n.name()
                copied_items.append({
                    "type": "query",
                    "name": qname,
                    "pos": (pos[0], pos[1]),
                })
            elif is_note:
                copied_items.append({
                    "type": "note",
                    "name": n.name(),
                    "note_text": n.get_property("note_text") or "",
                    "collapsed": bool(n.get_property("collapsed")),
                    "pos": (pos[0], pos[1]),
                })
            else:
                copied_items.append({
                    "type": "import_csv",
                    "name": n.name(),
                    "imports": n.get_imports() if hasattr(n, "get_imports") else [],
                    "pos": (pos[0], pos[1]),
                })

        self._clipboard_nodes = copied_items
        count = len(copied_items)
        self.status_bar.showMessage(f"Copied {count} node(s) to clipboard.", 3000)

    def _on_paste(self) -> None:
        """Paste focused text or paste copied query, CSV import, and note nodes from clipboard."""
        focus_w = QtWidgets.QApplication.focusWidget()
        if focus_w is not None and hasattr(self, "sql_editor_panel") and (
            focus_w is self.sql_editor_panel or self.sql_editor_panel.isAncestorOf(focus_w)
        ):
            if hasattr(focus_w, "paste"):
                focus_w.paste()
            return

        if not getattr(self, "_clipboard_nodes", None) or not self.report:
            return

        import re
        viewer = self.graph.viewer()
        cursor_pos = viewer.mapFromGlobal(QCursor.pos())
        scene_pos = viewer.mapToScene(cursor_pos)
        target_center_x, target_center_y = scene_pos.x(), scene_pos.y()

        # Calculate bounding center of source copied nodes to offset them to target
        min_x = min(item["pos"][0] for item in self._clipboard_nodes)
        min_y = min(item["pos"][1] for item in self._clipboard_nodes)
        max_x = max(item["pos"][0] for item in self._clipboard_nodes)
        max_y = max(item["pos"][1] for item in self._clipboard_nodes)
        center_orig_x = (min_x + max_x) / 2.0
        center_orig_y = (min_y + max_y) / 2.0

        offset_x = target_center_x - center_orig_x
        offset_y = target_center_y - center_orig_y

        # If pasted at almost the exact same location as original, offset slightly down-right
        if abs(offset_x) < 20 and abs(offset_y) < 20:
            offset_x += 40.0
            offset_y += 40.0

        new_nodes: List[BaseNode] = []
        for item in self._clipboard_nodes:
            new_pos = (item["pos"][0] + offset_x, item["pos"][1] + offset_y)
            if item["type"] == "query":
                orig_qname = item["name"]
                src_qinfo = self._get_working_query(orig_qname)
                if not src_qinfo or not src_qinfo.file_path or not src_qinfo.file_path.exists():
                    continue

                m = re.match(r"^(.*?)(?:_copy(\d*))?$", orig_qname)
                root_name = m.group(1) if m else orig_qname
                existing_names = {q.name for q in self.report.queries}
                candidate = f"{root_name}_copy"
                idx = 2
                while candidate in existing_names:
                    candidate = f"{root_name}_copy{idx}"
                    idx += 1

                try:
                    sql_content = src_qinfo.file_path.read_text(encoding="utf-8", errors="replace")
                    # Strip existing "# output: table_XX.csv" comments so the copied query gets freshly generated unique CSV tables
                    clean_lines = [
                        line for line in sql_content.splitlines(keepends=True)
                        if not re.match(r"^\s*(?:#|--)\s*out?put\s*:\s*[^\s;]+", line, re.IGNORECASE)
                    ]
                    sql_content = "".join(clean_lines)
                except Exception:
                    sql_content = ""

                if self.app_controller:
                    self.app_controller.add_query(candidate, template_sql=sql_content)
                    self.report = self.app_controller.active_report or self.report
                    self._refresh_left_queries()

                qnode = self.add_query_to_canvas(candidate, pos=new_pos)
                if qnode:
                    new_nodes.append(qnode)

            elif item["type"] == "import_csv":
                existing_names = {
                    n.name() for n in self.graph.all_nodes()
                    if isinstance(n, ImportCsvNode) or getattr(n, "type_", "") == "reporting.nodes.ImportCsvNode"
                }
                base_name = "Import Files"
                candidate = base_name
                idx = 2
                while candidate in existing_names:
                    candidate = f"{base_name} {idx}"
                    idx += 1

                inode: ImportCsvNode = self.graph.create_node(
                    "reporting.nodes.ImportCsvNode",
                    name=candidate,
                    pos=[new_pos[0], new_pos[1]],
                )
                self._node_positions[candidate] = (new_pos[0], new_pos[1])
                inode.set_imports(item.get("imports", []))
                self._sync_graph_topology()

                live_inode = next(
                    (
                        n for n in self.graph.all_nodes()
                        if (isinstance(n, ImportCsvNode) or getattr(n, "type_", "") == "reporting.nodes.ImportCsvNode")
                        and n.name() == candidate
                    ),
                    inode,
                )
                if live_inode:
                    new_nodes.append(live_inode)

            elif item["type"] == "note":
                existing_names = {
                    n.name() for n in self.graph.all_nodes()
                    if isinstance(n, NoteNode) or getattr(n, "type_", "") == "reporting.nodes.NoteNode"
                }
                base_name = item.get("name", "Note")
                candidate = base_name
                idx = 2
                while candidate in existing_names:
                    candidate = f"{base_name} {idx}"
                    idx += 1

                nnode: NoteNode = self.graph.create_node(
                    "reporting.nodes.NoteNode",
                    name=candidate,
                    pos=[new_pos[0], new_pos[1]],
                    selected=False,
                )
                note_text = item.get("note_text", "")
                if note_text:
                    try:
                        nnode.set_property("note_text", note_text, push_undo=False)
                    except Exception:
                        nnode.set_property("note_text", note_text)
                    if hasattr(nnode, "view") and hasattr(nnode.view, "set_note_text"):
                        nnode.view.set_note_text(note_text)
                collapsed = bool(item.get("collapsed", False))
                if collapsed:
                    try:
                        nnode.set_property("collapsed", True, push_undo=False)
                    except Exception:
                        nnode.set_property("collapsed", True)
                    if hasattr(nnode, "view") and hasattr(nnode.view, "set_collapsed"):
                        nnode.view.set_collapsed(True, emit_signal=False)

                self._node_positions[candidate] = (new_pos[0], new_pos[1])
                new_nodes.append(nnode)

        if new_nodes:
            self.graph.clear_selection()
            for n in new_nodes:
                n.set_selected(True)
            self._update_run_button_state()
            self._mark_dirty_and_schedule_save()
            self.status_bar.showMessage(f"Pasted {len(new_nodes)} node(s).", 3000)

    def _on_delete_selected(self) -> None:
        """Delete currently selected query, CSV import, group box, or note nodes and resynchronize topology if needed.

        Tables are automatically managed and cannot be directly deleted.
        """
        focus_w = QtWidgets.QApplication.focusWidget()
        if focus_w is not None and hasattr(self, "sql_editor_panel") and (
            focus_w is self.sql_editor_panel or self.sql_editor_panel.isAncestorOf(focus_w)
        ):
            return

        selected_nodes = self.graph.selected_nodes()
        deletable_exec_nodes = [
            n for n in selected_nodes
            if isinstance(n, (QueryNode, ImportCsvNode))
            or getattr(n, "type_", "") in ("reporting.nodes.QueryNode", "reporting.nodes.ImportCsvNode")
        ]
        deletable_group_nodes = [
            n for n in selected_nodes
            if isinstance(n, GroupBoxNode) or getattr(n, "type_", "") == "reporting.nodes.GroupBoxNode"
        ]
        deletable_note_nodes = [
            n for n in selected_nodes
            if isinstance(n, NoteNode) or getattr(n, "type_", "") == "reporting.nodes.NoteNode"
        ]
        deletable_nodes = deletable_exec_nodes + deletable_group_nodes + deletable_note_nodes
        if deletable_nodes:
            # If any ImportCsvNode is deleted, update saved csv_imports
            deleted_import_names = {
                n.name() for n in deletable_exec_nodes
                if isinstance(n, ImportCsvNode) or getattr(n, "type_", "") == "reporting.nodes.ImportCsvNode"
            }
            if deleted_import_names:
                current_imports = self.flow_controller.get_csv_imports()
                remaining_imports = [
                    imp for imp in current_imports
                    if imp.get("node_name") not in deleted_import_names
                ]
                self.flow_controller.set_csv_imports(remaining_imports)

            for n in deletable_note_nodes + deletable_group_nodes:
                self._node_positions.pop(n.name(), None)

            self.graph.delete_nodes(deletable_nodes)
            if deletable_exec_nodes:
                self._sync_graph_topology()
            self._mark_dirty_and_schedule_save()
            self.status_bar.showMessage(f"Deleted {len(deletable_nodes)} node(s).", 3000)
        else:
            selected_pipes = self._get_selected_pipes()
            if selected_pipes:
                self._delete_selected_blue_pipes()
            elif selected_nodes:
                self.status_bar.showMessage(
                    "Table boxes are managed automatically; only query, CSV import, group, and note nodes can be deleted.", 3000
                )

    def _auto_layout(self, direction: str = "horizontal") -> None:
        """Auto-format layout or align objects horizontally or vertically.

        If a GroupBox or >= 2 objects are selected, auto-formats only within the selection.
        If nothing or a single non-group object is selected, formats all objects on canvas.
        """
        selected_nodes = self.graph.selected_nodes()
        has_group_selected = any(
            isinstance(n, GroupBoxNode) or getattr(n, "type_", "") == "reporting.nodes.GroupBoxNode"
            for n in selected_nodes
        )
        is_scoped_selection = has_group_selected or len(selected_nodes) >= 2

        active_query_names: List[str] = []
        for node in self.graph.all_nodes():
            if isinstance(node, QueryNode) or getattr(node, "type_", "") == "reporting.nodes.QueryNode":
                qname = node.get_property("query_name") or node.name()
                if qname and qname not in active_query_names:
                    active_query_names.append(qname)

        active_queries = [self.report.get_query(name) for name in active_query_names if self.report.get_query(name)]
        csv_imports = self._collect_csv_import_data()

        new_positions = ProcessFlowGraphBuilder.auto_layout(
            self.graph,
            active_queries,
            direction=direction,
            import_csv_data=csv_imports,
            target_nodes=selected_nodes if is_scoped_selection else None,
        )
        self._node_positions.update(new_positions)
        if not is_scoped_selection:
            self._fit_graph_to_canvas()
        self._mark_dirty_and_schedule_save()

        dir_name = "Horizontal (Left-to-Right)" if direction == "horizontal" else "Vertical (Top-to-Bottom)"
        if is_scoped_selection:
            if has_group_selected:
                self.status_bar.showMessage(f"Auto-formatted selected group: {dir_name}", 3000)
            else:
                self.status_bar.showMessage(f"Auto-formatted selected objects: {dir_name}", 3000)
        else:
            self.status_bar.showMessage(f"Auto-formatted all objects: {dir_name}", 3000)

    def _align_selected_nodes(self, nodes: List[BaseNode], direction: str) -> None:
        """Align only the selected objects (tables, query boxes, import nodes)."""
        if len(nodes) < 2:
            self.status_bar.showMessage("Please select 2 or more objects to align.", 3000)
            return

        if direction == "horizontal":
            sorted_nodes = sorted(nodes, key=lambda n: (n.pos()[0], n.pos()[1]))
            center_y = sum(n.pos()[1] for n in nodes) / len(nodes)
            cur_x = min(n.pos()[0] for n in nodes)

            for node in sorted_nodes:
                w = max(node.view.boundingRect().width() if hasattr(node, "view") and node.view else 180.0, 180.0)
                actual_x = max(node.pos()[0], cur_x)
                node.set_pos(actual_x, center_y)
                self._node_positions[node.name()] = (actual_x, center_y)
                qname = node.get_property("query_name") if hasattr(node, "get_property") else None
                if qname:
                    self._node_positions[qname] = (actual_x, center_y)
                cur_x = actual_x + w + 50.0

            dir_msg = "Horizontally"
        else:
            sorted_nodes = sorted(nodes, key=lambda n: (n.pos()[1], n.pos()[0]))
            center_x = sum(n.pos()[0] for n in nodes) / len(nodes)
            cur_y = min(n.pos()[1] for n in nodes)

            for node in sorted_nodes:
                h = max(node.view.boundingRect().height() if hasattr(node, "view") and node.view else 60.0, 60.0)
                actual_y = max(node.pos()[1], cur_y)
                node.set_pos(center_x, actual_y)
                self._node_positions[node.name()] = (center_x, actual_y)
                qname = node.get_property("query_name") if hasattr(node, "get_property") else None
                if qname:
                    self._node_positions[qname] = (center_x, actual_y)
                cur_y = actual_y + h + 30.0

            dir_msg = "Vertically"

        # Redraw pipes
        for item in self.graph.viewer().scene().items():
            if hasattr(item, "reset"):
                try:
                    item.reset()
                except Exception:
                    pass

        self._mark_dirty_and_schedule_save()
        self.status_bar.showMessage(f"Aligned {len(nodes)} selected object(s) {dir_msg}.", 3000)

    def _on_save(self, show_popup: bool = True) -> None:
        """Save SQL editor changes when focused, otherwise save process flow graph state."""
        # If Ctrl+S is pressed while editing in the built-in SQL editor, save the active SQL file only
        if hasattr(self, "sql_editor_panel"):
            focus_w = QtWidgets.QApplication.focusWidget()
            if (
                focus_w is not None
                and (focus_w is self.sql_editor_panel or self.sql_editor_panel.isAncestorOf(focus_w))
            ):
                if self.sql_editor_panel.current_query_name():
                    self.sql_editor_panel.request_save()
                return

        if not getattr(self, "_has_active_report", True):
            return
        self._suppress_dirty = True
        try:
            session_data = self.graph.serialize_session()
            # Ensure no nodes are serialized as selected so reopening does not auto-select nodes
            if isinstance(session_data, dict) and "nodes" in session_data:
                for ndata in session_data["nodes"].values():
                    if isinstance(ndata, dict) and "selected" in ndata:
                        ndata["selected"] = False

            # Extract all query names present in the graph
            active_query_names: List[str] = []
            for node in self.graph.all_nodes():
                if isinstance(node, QueryNode) or node.type_ == "reporting.nodes.QueryNode":
                    qname = node.get_property("query_name") or node.name()
                    if qname not in active_query_names:
                        active_query_names.append(qname)

            # Retain or initialize parameter defaults
            existing_defaults = self.flow_controller.parameter_defaults
            for param in self.flow_controller.get_unique_parameters(active_query_names):
                if param not in existing_defaults:
                    existing_defaults[param] = ""

            # 1. Commit any pending query file renames to disk
            if self.app_controller and self._pending_query_renames:
                for orig_name, final_name in list(self._pending_query_renames.items()):
                    if orig_name != final_name:
                        self.app_controller.rename_query(orig_name, final_name)
                self._pending_query_renames.clear()
                self.report = self.app_controller.active_report or self.report
                self._refresh_left_queries()

            # Capture current zoom and pan center
            viewer = self.graph.viewer()
            sc = viewer.scene_center()
            center_coords = [float(sc[0]), float(sc[1])] if isinstance(sc, (list, tuple)) else [float(sc.x()), float(sc.y())]
            view_state = {
                "zoom": viewer.get_zoom(),
                "center": center_coords,
            }
            csv_imports = self._collect_csv_import_data()

            # Capture splitter sizes (preserve last expanded widths if collapsed)
            raw_sizes = self.splitter.sizes()
            cur_splitter_sizes = [
                self._last_left_width if (hasattr(self, "left_panel") and self.left_panel.is_collapsed()) else raw_sizes[0],
                raw_sizes[1],
                self._last_right_width if (hasattr(self, "right_panel") and self.right_panel.is_collapsed()) else raw_sizes[2],
            ]
            if self.app_controller and self.app_controller.repo:
                self.app_controller.repo.set_setting("flow_editor_splitter_sizes", ",".join(str(s) for s in cur_splitter_sizes))
                if hasattr(self, "left_panel"):
                    self.app_controller.repo.set_setting("flow_editor_left_collapsed", "1" if self.left_panel.is_collapsed() else "0")
                if hasattr(self, "right_panel"):
                    self.app_controller.repo.set_setting("flow_editor_right_collapsed", "1" if self.right_panel.is_collapsed() else "0")
                if hasattr(self, "center_splitter") and self._sql_panel_open:
                    csizes = self.center_splitter.sizes()
                    if len(csizes) == 2 and csizes[1] >= SqlEditorPanel.MINIMUM_WIDTH:
                        self._last_sql_panel_width = csizes[1]
                self._persist_sql_panel_state()

            # Collect parameters and date options from overlay if present
            date_options = {}
            sel_filename_date_param = None
            has_report_date = False
            if hasattr(self, "param_overlay"):
                overlay_vals = self.param_overlay.get_parameter_values()
                existing_defaults.update(overlay_vals)
                date_options = self.param_overlay.get_date_option_selections()
                sel_filename_date_param = self.param_overlay.get_selected_filename_date_param()
                has_report_date = self.param_overlay.has_report_date()
                if not has_report_date:
                    existing_defaults.pop("Report Date", None)
                    date_options.pop("Report Date", None)

            flow_path = getattr(self.flow_controller, "file_path", None)
            if flow_path and self.app_controller and hasattr(self.app_controller, "watcher"):
                from reporting_app.persistence.flow_storage import FlowStorage

                self.app_controller.watcher.suppress(Path(flow_path))
                self.app_controller.watcher.suppress(FlowStorage.get_meta_path(Path(flow_path)))

            self.flow_controller.save_flow(
                active_query_names=active_query_names,
                parameter_defaults=existing_defaults,
                graph_session=session_data,
                show_full_table_names=self.show_full_table_names,
                csv_filenames=self.flow_controller.get_csv_filenames(),
                csv_imports=csv_imports,
                view_state=view_state,
                splitter_sizes=cur_splitter_sizes,
                parameter_date_options=date_options,
                selected_filename_date_param=sel_filename_date_param,
                has_report_date=has_report_date,
                lan_output_folder=self.flow_controller.get_lan_output_folder(),
            )

            if self.app_controller:
                self.app_controller.scan()
                self.report = self.app_controller.active_report or self.report
                self._refresh_left_queries()

            # Clear dirty flag and auto-save timer
            if hasattr(self, "_auto_save_timer"):
                self._auto_save_timer.stop()
            self._is_dirty = False
            self._update_dirty_ui()

            self.status_bar.showMessage("Process flow saved successfully.", 4000)
            if show_popup:
                QMessageBox.information(self, "Saved", f"Process flow '{self.flow_controller.flow_name}' saved.")
        finally:
            self._suppress_dirty = False

    def _on_nodes_moved_on_canvas(self, node_data: dict) -> None:
        """Update cached node positions when nodes (or group boxes) are moved on canvas."""
        for node_view in (node_data or {}):
            node = self.graph.get_node_by_id(getattr(node_view, "id", None))
            if not node:
                continue
            pos = node.pos()
            if not (isinstance(node, GroupBoxNode) or getattr(node, "type_", "") == "reporting.nodes.GroupBoxNode"):
                self._node_positions[node.name()] = (float(pos[0]), float(pos[1]))
                qname = node.get_property("query_name") if hasattr(node, "get_property") else None
                if qname:
                    self._node_positions[qname] = (float(pos[0]), float(pos[1]))
                box_key = node.get_property("box_key") if hasattr(node, "get_property") else None
                if box_key:
                    self._node_positions[box_key] = (float(pos[0]), float(pos[1]))
        self._mark_dirty_and_schedule_save()

    def _on_backdrop_updated(self, node_id: str, update_type: str, size_data: dict) -> None:
        """Handle group box resize events from the bottom-right sizer handle."""
        node = self.graph.get_node_by_id(node_id)
        if node and isinstance(size_data, dict):
            if "width" in size_data:
                node.model.width = float(size_data["width"])
            if "height" in size_data:
                node.model.height = float(size_data["height"])
            if "pos" in size_data and isinstance(size_data["pos"], (list, tuple)) and len(size_data["pos"]) >= 2:
                node.model.pos = [float(size_data["pos"][0]), float(size_data["pos"][1])]
        self._mark_dirty_and_schedule_save()

    def _wire_auto_save_signals(self) -> None:
        """Connect graph, parameter, and UI mutation signals to the auto-save change tracker."""
        # 1. Graph node and pipe mutations
        self.graph.nodes_deleted.connect(lambda *_: self._mark_dirty_and_schedule_save())
        self.graph.port_connected.connect(lambda *_: self._mark_dirty_and_schedule_save())
        self.graph.port_disconnected.connect(lambda *_: self._mark_dirty_and_schedule_save())

        # 2. Viewer node movements and group box resize
        viewer = self.graph.viewer()
        if hasattr(viewer, "moved_nodes"):
            viewer.moved_nodes.connect(self._on_nodes_moved_on_canvas)
        if hasattr(viewer, "node_backdrop_updated"):
            viewer.node_backdrop_updated.connect(self._on_backdrop_updated)

        # 3. Canvas Parameter Overlay edits
        if hasattr(self, "param_overlay"):
            self.param_overlay.parameter_changed.connect(lambda *_: self._mark_dirty_and_schedule_save())
            self.param_overlay.filename_date_changed.connect(lambda *_: self._mark_dirty_and_schedule_save())

    def _mark_dirty_and_schedule_save(self) -> None:
        """Mark editor state as dirty and start/restart the debounce timer if auto-save is enabled."""
        if getattr(self, "_suppress_dirty", False):
            return

        self._is_dirty = True
        self._update_dirty_ui()

        if getattr(self, "auto_save_enabled", True):
            self._auto_save_timer.start()

    def _update_dirty_ui(self) -> None:
        """Update window title and Save button indicator based on dirty state."""
        if not getattr(self, "_has_active_report", True):
            self.setWindowTitle("Reporting Front End - Process Flow Editor")
            return
        base_title = f"Process Flow - {self.report.name} - {self.flow_controller.flow_name}"
        if self._is_dirty:
            self.setWindowTitle(f"● {base_title} *")
            if hasattr(self, "save_btn"):
                self.save_btn.setText("💾*")
                self.save_btn.setToolTip("Save Process Flow (Ctrl+S) - Unsaved changes")
        else:
            self.setWindowTitle(base_title)
            if hasattr(self, "save_btn"):
                self.save_btn.setText("💾")
                self.save_btn.setToolTip("Save Process Flow (Ctrl+S)")

    def _on_auto_save_toggled(self, checked: bool) -> None:
        """Handle user toggling the Auto-Save checkbox in the toolbar."""
        self.auto_save_enabled = checked
        if self.app_controller and self.app_controller.repo:
            self.app_controller.repo.set_setting("flow_editor_auto_save", "1" if checked else "0")

        if checked and self._is_dirty:
            self._auto_save_timer.start()
        elif not checked:
            self._auto_save_timer.stop()

        if hasattr(self, "sql_editor_panel"):
            self.sql_editor_panel.set_auto_save_enabled(checked)

        status_txt = (
            "Auto-Save enabled (process flow & SQL files)."
            if checked
            else "Auto-Save disabled. Unsaved changes will be prompted on close."
        )
        self.status_bar.showMessage(status_txt, 3000)

    def _on_auto_save_timeout(self) -> None:
        """Called when debounce timer fires: silently save the process flow."""
        if self.auto_save_enabled and self._is_dirty:
            try:
                self._on_save(show_popup=False)
                from datetime import datetime
                now_str = datetime.now().strftime("%H:%M:%S")
                self.status_bar.showMessage(f"Auto-saved at {now_str}.", 3000)
            except Exception as e:
                logger.warning(f"Auto-save failed: {e}")

    def closeEvent(self, event) -> None:
        """Handle window close: check for unsaved SQL or flow changes and persist window layout."""
        if not self._prompt_unsaved_sql_panel_changes():
            event.ignore()
            return

        if self._is_dirty:
            if self.auto_save_enabled:
                # Flush pending auto-save immediately
                try:
                    self._on_save(show_popup=False)
                except Exception as e:
                    logger.warning(f"Auto-save on close failed: {e}")
            else:
                # Auto-save is disabled: prompt user to save, discard, or cancel
                msg_box = QMessageBox(self)
                msg_box.setWindowTitle("Unsaved Changes")
                msg_box.setText(f"Process flow '{self.flow_controller.flow_name}' has unsaved changes.")
                msg_box.setInformativeText("Do you want to save your changes before closing?")
                msg_box.setStandardButtons(QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel)
                msg_box.setDefaultButton(QMessageBox.Save)
                reply = msg_box.exec()

                if reply == QMessageBox.Save:
                    try:
                        self._on_save(show_popup=False)
                    except Exception as e:
                        QMessageBox.critical(self, "Save Error", f"Failed to save process flow: {e}")
                        event.ignore()
                        return
                elif reply == QMessageBox.Discard:
                    pass
                else:  # Cancel
                    event.ignore()
                    return

        try:
            if hasattr(self, "splitter"):
                raw_sizes = self.splitter.sizes()
                cur_sizes = [
                    self._last_left_width if (hasattr(self, "left_panel") and self.left_panel.is_collapsed()) else raw_sizes[0],
                    raw_sizes[1],
                    self._last_right_width if (hasattr(self, "right_panel") and self.right_panel.is_collapsed()) else raw_sizes[2],
                ]
                if self.app_controller and self.app_controller.repo:
                    self.app_controller.repo.set_setting("flow_editor_splitter_sizes", ",".join(str(s) for s in cur_sizes))
                    if hasattr(self, "left_panel"):
                        self.app_controller.repo.set_setting("flow_editor_left_collapsed", "1" if self.left_panel.is_collapsed() else "0")
                    if hasattr(self, "right_panel"):
                        self.app_controller.repo.set_setting("flow_editor_right_collapsed", "1" if self.right_panel.is_collapsed() else "0")
                    if hasattr(self, "center_splitter") and getattr(self, "_sql_panel_open", False):
                        csizes = self.center_splitter.sizes()
                        if len(csizes) == 2 and csizes[1] >= SqlEditorPanel.MINIMUM_WIDTH:
                            self._last_sql_panel_width = csizes[1]
                    self._persist_sql_panel_state()
        except Exception as e:
            logger.debug(f"Error saving splitter sizes on close: {e}")

        # Stop debounce auto-save timer, shut down execution tab & preview workers, and delete temp preview files
        self._is_closing = True
        if hasattr(self, "_bq_status_listener"):
            try:
                unregister_connection_status_listener(self._bq_status_listener)
            except Exception:
                pass
        if hasattr(self, "_auto_save_timer") and self._auto_save_timer.isActive():
            self._auto_save_timer.stop()
        if hasattr(self, "execution_tab"):
            self.execution_tab.shutdown()
        if hasattr(self, "sql_editor_panel"):
            self.sql_editor_panel.shutdown()
        if hasattr(self, "result_preview_cache"):
            self.result_preview_cache.cleanup()

        # Clear side panel tree/list item references cleanly before C++ teardown
        if hasattr(self, "left_panel") and hasattr(self.left_panel, "clear_items"):
            try:
                self.left_panel.clear_items()
            except Exception:
                pass
        if hasattr(self, "right_panel") and hasattr(self.right_panel, "clear_items"):
            try:
                self.right_panel.clear_items()
            except Exception:
                pass

        # Disconnect controller signals
        if self.app_controller:
            signals_to_disconnect = [
                (self.app_controller.active_report_changed, self._on_report_updated_from_controller),
                (self.app_controller.reports_updated, self._on_controller_reports_updated),
                (self.app_controller.process_flows_updated, self._on_controller_flows_updated),
                (self.app_controller.queries_updated, self._on_controller_queries_updated),
                (self.app_controller.status_changed, self._on_controller_status_changed),
            ]
            if hasattr(self.app_controller, "watcher") and self.app_controller.watcher is not None:
                signals_to_disconnect.append(
                    (self.app_controller.watcher.file_changed, self._on_watched_file_changed)
                )
            for sig, slot in signals_to_disconnect:
                try:
                    sig.disconnect(slot)
                except Exception:
                    pass

        # Cancel any active live connection on viewer and close graph
        try:
            viewer = self.graph.viewer()
            if hasattr(viewer, "end_live_connection"):
                viewer.end_live_connection()
            if hasattr(self, "graph"):
                self.graph.close()
        except Exception:
            pass

        self.hide()
        event.accept()
        super().closeEvent(event)

    def _safe_selected_nodes(self) -> List[BaseNode]:
        """Safely retrieve currently selected nodes from NodeGraphQt without raising on deleted view IDs."""
        try:
            return list(self.graph.selected_nodes())
        except KeyError:
            nodes_map = getattr(getattr(self.graph, "_model", None), "nodes", {}) or {}
            viewer = self.graph.viewer()
            scene = viewer.scene() if viewer else None
            if not scene:
                return []
            res: List[BaseNode] = []
            for item in scene.selectedItems():
                nid = getattr(item, "id", None)
                if nid in nodes_map:
                    node = self.graph.get_node_by_id(nid)
                    if node is not None:
                        res.append(node)
            return res

    def _get_selected_query_nodes(self) -> List[BaseNode]:
        """Return list of selected QueryNode and ImportCsvNode objects."""
        return [
            n for n in self._safe_selected_nodes()
            if isinstance(n, (QueryNode, ImportCsvNode))
            or getattr(n, "type_", "") in ("reporting.nodes.QueryNode", "reporting.nodes.ImportCsvNode")
        ]

    def _get_single_selected_query_node_name(self) -> Optional[str]:
        """Return query name when exactly one QueryNode is selected on the canvas, else None."""
        selected = self._safe_selected_nodes()
        if len(selected) != 1:
            return None
        node = selected[0]
        if isinstance(node, QueryNode) or getattr(node, "type_", "") == "reporting.nodes.QueryNode":
            qname = node.get_property("query_name") or node.name()
            return str(qname).strip() if qname else None
        return None

    def _restore_query_node_selection(self, query_name: Optional[str]) -> None:
        """Select only the QueryNode matching query_name on the canvas without re-triggering SQL switch."""
        self._restoring_node_selection = True
        try:
            self.graph.clear_selection()
            viewer = self.graph.viewer()
            if viewer and viewer.scene():
                viewer.scene().clearSelection()
            if query_name:
                for node in self.graph.all_nodes():
                    if isinstance(node, QueryNode) or getattr(node, "type_", "") == "reporting.nodes.QueryNode":
                        if (node.get_property("query_name") or node.name()) == query_name:
                            node.set_selected(True)
                            break
        finally:
            self._restoring_node_selection = False

    def _reset_canvas_drag_state(self) -> None:
        """Clear any active canvas pan/marquee/grab state so modal dialogs never lock pan mode."""
        self._empty_canvas_press_pos = None
        self._did_pan_canvas = False
        try:
            viewer = self.graph.viewer()
            if not viewer:
                return
            viewer.LMB_state = False
            viewer.MMB_state = False
            viewer.RMB_state = False
            if hasattr(viewer, "_rubber_band") and viewer._rubber_band:
                viewer._rubber_band.isActive = False
                viewer._rubber_band.hide()
            if hasattr(viewer, "viewport") and viewer.viewport():
                viewer.viewport().unsetCursor()
            scene = viewer.scene() if hasattr(viewer, "scene") else None
            if scene and scene.mouseGrabberItem():
                try:
                    scene.mouseGrabberItem().ungrabMouse()
                except Exception:
                    pass
        except Exception:
            pass

    def _finish_cancelled_sql_switch(self) -> None:
        """Complete deferred cleanup after cancelling an unsaved-SQL node switch."""
        self._cancelled_sql_switch_in_event = False
        if not getattr(self, "_is_closing", False) and self._sql_panel_query_name:
            self._restore_query_node_selection(self._sql_panel_query_name)
        self._reset_canvas_drag_state()

    def _record_sql_panel_disk_state(self, file_path: Optional[Path], disk_text: str) -> None:
        """Record the baseline disk contents and mtime for the open SQL editor file."""
        if file_path is None:
            self._sql_panel_file_path = None
            self._sql_panel_disk_text = ""
            self._sql_panel_disk_mtime_ns = None
            return
        try:
            resolved = Path(file_path).resolve()
        except Exception:
            resolved = Path(file_path)
        self._sql_panel_file_path = resolved
        self._sql_panel_disk_text = disk_text
        try:
            self._sql_panel_disk_mtime_ns = resolved.stat().st_mtime_ns if resolved.exists() else None
        except Exception:
            self._sql_panel_disk_mtime_ns = None

    def _on_watched_file_changed(self, file_path: Path) -> None:
        """React immediately when FileWatcherService sees a disk change on the open SQL file."""
        if getattr(self, "_is_closing", False) or getattr(self, "_switching_flow", False):
            return
        active_path = getattr(self, "_sql_panel_file_path", None)
        if not active_path:
            return
        try:
            if Path(file_path).resolve() == active_path.resolve():
                self._check_active_sql_file_external_changes()
        except Exception:
            pass

    def _check_active_sql_file_external_changes(self) -> bool:
        """Detect external disk changes for the SQL file open in SqlEditorPanel.

        Returns True when an active conflict exists (editor dirty and disk modified).
        If the editor is clean and disk changed, reloads cleanly without a banner.
        """
        if not hasattr(self, "sql_editor_panel") or not self._sql_panel_query_name:
            return False
        file_path = getattr(self, "_sql_panel_file_path", None)
        if not file_path or not file_path.exists():
            return self.sql_editor_panel.has_external_conflict()

        try:
            cur_mtime_ns = file_path.stat().st_mtime_ns
            disk_text = file_path.read_text(encoding="utf-8", errors="replace")
        except Exception as e:
            logger.debug(f"Failed reading SQL file {file_path} during external change check: {e}")
            return self.sql_editor_panel.has_external_conflict()

        if disk_text == self._sql_panel_disk_text:
            self._sql_panel_disk_mtime_ns = cur_mtime_ns
            return self.sql_editor_panel.has_external_conflict()

        if not self.sql_editor_panel.is_dirty():
            had_focus = self.sql_editor_panel.editor.hasFocus()
            old_pos = self.sql_editor_panel.editor.textCursor().position()
            self.sql_editor_panel.load_query(self._sql_panel_query_name, disk_text)
            self._record_sql_panel_disk_state(file_path, disk_text)
            if had_focus:
                cur = self.sql_editor_panel.editor.textCursor()
                cur.setPosition(min(old_pos, len(disk_text)))
                self.sql_editor_panel.editor.setTextCursor(cur)
                self.sql_editor_panel.editor.setFocus()
            return False

        # In-app editor has unsaved edits AND disk changed externally: show #1F384E conflict banner
        self.sql_editor_panel.set_external_modification_detected(True)
        return True

    def _on_sql_panel_external_reload(self, query_name: str) -> None:
        """Handle 'Reload' from the external-change banner: discard local edits and load disk SQL."""
        qinfo = self._get_working_query(query_name)
        if not qinfo or not qinfo.file_path or not qinfo.file_path.exists():
            QMessageBox.warning(self, "Reload Error", f"Could not locate SQL file for '{query_name}'.")
            return

        file_path = Path(qinfo.file_path)
        try:
            disk_sql = file_path.read_text(encoding="utf-8", errors="replace")
        except Exception as e:
            QMessageBox.critical(self, "Reload Error", f"Failed to read SQL file:\n{e}")
            return

        old_tables = (list(qinfo.input_tables), list(qinfo.output_tables))
        old_csvs = list(qinfo.output_csv_tables)
        old_params = [p.name for p in qinfo.parameters]
        qinfo.ensure_parsed(force=True)
        try:
            disk_sql = file_path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            pass

        if hasattr(self, "sql_editor_panel"):
            self.sql_editor_panel.load_query(query_name, disk_sql)
        self._record_sql_panel_disk_state(file_path, disk_sql)

        if qinfo.output_csv_tables:
            self.flow_controller.set_csv_filename(qinfo.name, ", ".join(qinfo.output_csv_tables))
        else:
            self.flow_controller.get_csv_filenames().pop(qinfo.name, None)

        new_tables = (list(qinfo.input_tables), list(qinfo.output_tables))
        new_csvs = list(qinfo.output_csv_tables)
        new_params = [p.name for p in qinfo.parameters]
        if new_params != old_params or new_tables != old_tables or new_csvs != old_csvs:
            self._syncing_sql_topology = True
            try:
                for node in self.graph.all_nodes():
                    if isinstance(node, QueryNode) or getattr(node, "type_", "") == "reporting.nodes.QueryNode":
                        if (node.get_property("query_name") or node.name()) == query_name:
                            node.set_parameters(qinfo.parameter_names)
                if new_tables != old_tables or new_csvs != old_csvs:
                    self._sync_graph_topology()
                    self._restore_query_node_selection(query_name)
                else:
                    self._refresh_parameter_overlay()
            finally:
                self._syncing_sql_topology = False

        if hasattr(self, "status_bar"):
            self.status_bar.showMessage(f"Reloaded '{query_name}' from disk.", 3000)

    def _on_sql_panel_external_ignore(self, query_name: str) -> None:
        """Handle 'Ignore' when Auto-Save is off: acknowledge disk revision and keep unsaved edits."""
        qinfo = self._get_working_query(query_name)
        file_path = Path(qinfo.file_path) if (qinfo and qinfo.file_path) else getattr(self, "_sql_panel_file_path", None)
        if file_path and file_path.exists():
            try:
                disk_sql = file_path.read_text(encoding="utf-8", errors="replace")
                self._record_sql_panel_disk_state(file_path, disk_sql)
            except Exception:
                pass
        if hasattr(self, "sql_editor_panel"):
            self.sql_editor_panel.set_external_modification_detected(False)
        if hasattr(self, "status_bar"):
            self.status_bar.showMessage(f"Ignored external change to '{query_name}'. Keeping local edits.", 3000)

    def _on_sql_panel_external_overwrite(self, query_name: str, sql_text: str) -> None:
        """Handle 'Overwrite' when Auto-Save is on: write local edits over external disk changes."""
        self._on_sql_panel_save_requested(query_name, sql_text, is_auto_save=False)

    def _prompt_unsaved_sql_panel_changes(
        self,
        allow_auto_save: bool = True,
        action_text: str = "continuing",
    ) -> bool:
        """Handle unsaved SQL editor changes via auto-save (when allowed) or Save/Discard/Cancel prompt."""
        if not hasattr(self, "sql_editor_panel") or not self.sql_editor_panel.is_dirty():
            return True

        self.sql_editor_panel.stop_auto_save_timer()
        has_conflict = self._check_active_sql_file_external_changes()
        qname = self.sql_editor_panel.current_query_name() or "query"

        if allow_auto_save and getattr(self, "auto_save_enabled", False) and not has_conflict:
            return self._on_sql_panel_save_requested(
                qname,
                self.sql_editor_panel.current_sql_text(),
                is_auto_save=True,
            )

        self._reset_canvas_drag_state()
        self._prompting_sql_save = True
        try:
            msg_box = QMessageBox(self)
            msg_box.setWindowTitle("Unsaved SQL Changes")
            msg_box.setText(f"Query '{qname}' has unsaved SQL changes in the SQL editor.")
            info = f"Do you want to save your SQL changes before {action_text}?"
            if has_conflict:
                info += "\n\nNote: This file was also modified externally on disk."
            msg_box.setInformativeText(info)
            msg_box.setStandardButtons(QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel)
            msg_box.setDefaultButton(QMessageBox.Save)
            reply = msg_box.exec()
        finally:
            self._prompting_sql_save = False

        self._reset_canvas_drag_state()

        if reply == QMessageBox.Save:
            return self._on_sql_panel_save_requested(
                qname,
                self.sql_editor_panel.current_sql_text(),
                is_auto_save=False,
            )
        if reply == QMessageBox.Discard:
            qinfo = self._get_working_query(qname)
            file_path = Path(qinfo.file_path) if (qinfo and qinfo.file_path) else getattr(self, "_sql_panel_file_path", None)
            disk_sql = ""
            if file_path and file_path.exists():
                try:
                    disk_sql = file_path.read_text(encoding="utf-8", errors="replace")
                except Exception:
                    disk_sql = ""
            self._record_sql_panel_disk_state(file_path, disk_sql)
            self.sql_editor_panel.mark_saved(disk_sql)
            return True
        return False

    def _prompt_unsaved_sql_before_run(self) -> bool:
        """Always prompt Save, Discard, or Cancel before running if any SQL file is unsaved."""
        return self._prompt_unsaved_sql_panel_changes(
            allow_auto_save=False,
            action_text="running",
        )

    def _get_preview_row_limit(self) -> int:
        """Return configured maximum number of rows for query Results Preview."""
        if self.app_controller and self.app_controller.repo:
            return self.app_controller.repo.get_preview_row_limit()
        return 100

    def _get_active_parameters_and_filename_date(self) -> Tuple[Dict[str, str], str]:
        """Collect effective flow parameter values and resolved filename_date token."""
        param_values = dict(self.flow_controller.parameter_defaults) if self.flow_controller else {}
        filename_date = ""
        if hasattr(self, "param_overlay"):
            try:
                if hasattr(self.param_overlay, "refresh_calculated_dates"):
                    self.param_overlay.refresh_calculated_dates()
                param_values.update(self.param_overlay.get_parameter_values())
                filename_date = self.param_overlay.get_filename_date()
            except Exception:
                pass
        if not filename_date and self.flow_controller:
            sel_param = self.flow_controller.get_selected_filename_date_param()
            if sel_param and sel_param in param_values:
                filename_date = param_values[sel_param]
            else:
                for k, v in param_values.items():
                    if any(token in k.lower() for token in ("date", "dt", "day", "month", "year")):
                        filename_date = v
                        break
        return param_values, filename_date

    def _get_single_selected_table_box_node(self) -> Optional[TableBoxNode]:
        """Return TableBoxNode when exactly one Output Tables / Output CSV / Input Tables box is selected."""
        selected = self._safe_selected_nodes()
        if len(selected) != 1:
            return None
        node = selected[0]
        if isinstance(node, TableBoxNode) or getattr(node, "type_", "") == "reporting.nodes.TableBoxNode":
            box_type = ""
            if hasattr(node, "get_property"):
                box_type = str(node.get_property("box_type") or "")
            if not box_type:
                box_type = str(getattr(getattr(node, "view", None), "table_box_type", "") or "")
            if box_type in ("Output Tables", "Output CSV", "Input Tables"):
                return node
        return None

    def _find_import_csv_node_for_input_box(
        self, node: TableBoxNode, query_owner: str
    ) -> Optional[ImportCsvNode]:
        """Locate the ImportCsvNode fed by an 'Input Tables' TableBoxNode, if any."""
        out_port = node.get_output("out_tables") if hasattr(node, "get_output") else None
        if out_port is not None and hasattr(out_port, "connected_ports"):
            for cp in out_port.connected_ports():
                cnode = cp.node() if hasattr(cp, "node") else None
                if cnode is not None and (
                    isinstance(cnode, ImportCsvNode)
                    or getattr(cnode, "type_", "") == "reporting.nodes.ImportCsvNode"
                ):
                    return cnode
        if query_owner and getattr(self, "graph", None) is not None:
            for gnode in self.graph.all_nodes():
                if (
                    isinstance(gnode, ImportCsvNode)
                    or getattr(gnode, "type_", "") == "reporting.nodes.ImportCsvNode"
                ) and getattr(gnode, "name", lambda: "")() == query_owner:
                    return gnode
        return None

    def _build_table_box_preview_spec(self, node: TableBoxNode) -> TableBoxPreviewSpec:
        """Build cache keys and refresh metadata for every entry in a TableBoxNode."""
        box_type = (
            (node.get_property("box_type") if hasattr(node, "get_property") else "")
            or getattr(getattr(node, "view", None), "table_box_type", "")
            or "Output Tables"
        )
        query_owner = str((node.get_property("query_owner") if hasattr(node, "get_property") else "") or "").strip()

        raw_list = [str(x).strip() for x in (getattr(node, "raw_tables", []) or []) if str(x).strip()]
        if not raw_list and hasattr(node, "get_property"):
            saved_json = node.get_property("raw_tables_json")
            if saved_json:
                try:
                    parsed = json.loads(saved_json)
                    if isinstance(parsed, list):
                        raw_list = [str(x).strip() for x in parsed if str(x).strip()]
                except Exception:
                    pass

        param_values, filename_date = self._get_active_parameters_and_filename_date()
        wb_dataset = ""
        if self.app_controller and self.app_controller.repo:
            wb_dataset = self.app_controller.repo.get_workbench_dataset().strip()
        default_project = wb_dataset.split(".")[0].strip() if "." in wb_dataset else ""

        items: List[TablePreviewItemSpec] = []
        if box_type == "Output CSV":
            outputs_dir = (self.report.folder_path / "outputs") if self.report else Path("outputs")
            qinfo = self._get_working_query(query_owner) if query_owner else None
            sql_file_path = qinfo.file_path if (qinfo and qinfo.file_path) else None

            for raw_entry in raw_list:
                raw_csv = substitute_parameters(raw_entry, param_values)
                resolved_name = format_filename_with_date(raw_csv, filename_date) if filename_date else raw_csv
                if not resolved_name.lower().endswith(".csv"):
                    resolved_name = f"{resolved_name}.csv"
                raw_csv_name = raw_csv if raw_csv.lower().endswith(".csv") else f"{raw_csv}.csv"

                csv_path = outputs_dir / resolved_name
                fallback_csv_path = outputs_dir / raw_csv_name
                fb_keys: List[str] = []
                fb_key = make_csv_cache_key(fallback_csv_path)
                primary_key = make_csv_cache_key(csv_path)
                if fb_key != primary_key:
                    fb_keys.append(fb_key)

                items.append(
                    TablePreviewItemSpec(
                        cache_key=primary_key,
                        fallback_keys=fb_keys,
                        label=resolved_name,
                        full_name=str(csv_path),
                        kind="csv",
                        csv_path=csv_path,
                        fallback_csv_path=fallback_csv_path,
                        query_name=query_owner,
                        sql_file_path=sql_file_path,
                    )
                )
        else:
            local_file_exts = {".csv", ".xlsx", ".xlsm", ".xls"}
            imp_node = (
                self._find_import_csv_node_for_input_box(node, query_owner)
                if box_type == "Input Tables"
                else None
            )
            imp_items = (
                imp_node.get_imports()
                if (imp_node is not None and hasattr(imp_node, "get_imports"))
                else []
            )
            inputs_dir = (self.report.folder_path / "inputs") if self.report else None

            for idx, raw_tbl in enumerate(raw_list):
                matched_imp: Optional[dict] = None
                if box_type == "Input Tables" and imp_items:
                    if idx < len(imp_items):
                        cand_path = (imp_items[idx].get("file_path") or imp_items[idx].get("csv_path") or "").strip()
                        if cand_path == raw_tbl:
                            matched_imp = imp_items[idx]
                    if matched_imp is None:
                        for imp_entry in imp_items:
                            cand_path = (imp_entry.get("file_path") or imp_entry.get("csv_path") or "").strip()
                            if cand_path == raw_tbl:
                                matched_imp = imp_entry
                                break

                is_local_input = box_type == "Input Tables" and (
                    matched_imp is not None or Path(raw_tbl).suffix.lower() in local_file_exts
                )
                if is_local_input:
                    meta = matched_imp or {}
                    has_headers = bool(meta.get("has_headers", True))
                    raw_sheet = meta.get("sheet_name")
                    sheet_name = str(raw_sheet).strip() if isinstance(raw_sheet, str) and raw_sheet.strip() else None
                    date_option = str(meta.get("date_option") or "Flow Date").strip() or "Flow Date"

                    from datetime import date

                    resolved_f_path = raw_tbl
                    effective_date = calculate_import_file_date(
                        date_option,
                        flow_date=filename_date,
                        ref_date=date.today(),
                    )
                    if effective_date:
                        resolved_f_path = format_filename_with_date(raw_tbl, effective_date)

                    primary_path = Path(resolved_f_path)
                    fallback_path = Path(raw_tbl)
                    if not primary_path.is_absolute() and inputs_dir is not None:
                        cand = inputs_dir / primary_path
                        if cand.exists() or not primary_path.exists():
                            primary_path = cand
                    if not fallback_path.is_absolute() and inputs_dir is not None:
                        cand_fb = inputs_dir / fallback_path
                        if cand_fb.exists() or not fallback_path.exists():
                            fallback_path = cand_fb

                    primary_key = make_file_cache_key(primary_path, sheet_name=sheet_name)
                    fb_keys = []
                    fb_key = make_file_cache_key(fallback_path, sheet_name=sheet_name)
                    if fb_key != primary_key:
                        fb_keys.append(fb_key)

                    disp_label = Path(resolved_f_path.replace("\\", "/")).name or resolved_f_path
                    if sheet_name:
                        disp_label = f"{disp_label} ({sheet_name})"

                    items.append(
                        TablePreviewItemSpec(
                            cache_key=primary_key,
                            fallback_keys=fb_keys,
                            label=disp_label,
                            full_name=str(primary_path),
                            kind="input_file",
                            csv_path=primary_path,
                            fallback_csv_path=fallback_path if fallback_path != primary_path else None,
                            query_name=query_owner,
                            has_headers=has_headers,
                            sheet_name=sheet_name,
                        )
                    )
                    continue

                sub_tbl = substitute_parameters(raw_tbl, param_values)
                norm_tbl = normalize_bq_table_ref(
                    sub_tbl,
                    default_project=default_project,
                    workbench_dataset=wb_dataset,
                )
                primary_key = make_bq_cache_key(norm_tbl)
                fb_keys = []
                for cand in (make_bq_cache_key(sub_tbl), make_bq_cache_key(raw_tbl)):
                    if cand != primary_key and cand not in fb_keys:
                        fb_keys.append(cand)

                short_lbl = norm_tbl if self.show_full_table_names else norm_tbl.split(".")[-1]
                items.append(
                    TablePreviewItemSpec(
                        cache_key=primary_key,
                        fallback_keys=fb_keys,
                        label=short_lbl,
                        full_name=norm_tbl,
                        kind="bq_table",
                        bq_table_ref=norm_tbl,
                        query_name=query_owner,
                    )
                )

        return TableBoxPreviewSpec(
            node_id=str(node.id),
            box_type=str(box_type),
            query_owner=query_owner,
            items=items,
            parameters=param_values,
            project_id=default_project,
            workbench_dataset=wb_dataset,
        )

    def _on_previews_cached(self, _keys: list) -> None:
        """Refresh the open Results Preview panel when query/flow execution caches new results."""
        if hasattr(self, "sql_editor_panel") and self.sql_editor_panel.is_showing_results_preview():
            self.sql_editor_panel.results_preview.reload_from_cache()

    def _sync_sql_panel_with_selection(self, force_reload: bool = False) -> None:
        """Load the selected QueryNode's SQL or TableBoxNode's Results Preview into the side panel."""
        if (
            not hasattr(self, "sql_editor_panel")
            or getattr(self, "_restoring_node_selection", False)
            or getattr(self, "_is_closing", False)
            or getattr(self, "_switching_flow", False)
            or getattr(self, "_prompting_sql_save", False)
            or getattr(self, "_syncing_sql_topology", False)
        ):
            return

        if getattr(self, "_cancelled_sql_switch_in_event", False):
            self._restore_query_node_selection(self._sql_panel_query_name)
            return

        target_qname = self._get_single_selected_query_node_name()
        target_tbox = None if target_qname else self._get_single_selected_table_box_node()

        if target_qname:
            target_state: Tuple[str, Optional[str]] = ("query", target_qname)
        elif target_tbox is not None:
            target_state = ("table_box", str(target_tbox.id))
        else:
            target_state = ("none", None)

        if self._sql_panel_query_name:
            current_state: Tuple[str, Optional[str]] = ("query", self._sql_panel_query_name)
        elif self._sql_panel_table_box_id:
            current_state = ("table_box", str(self._sql_panel_table_box_id))
        else:
            current_state = ("none", None)

        if not force_reload and target_state == current_state:
            return

        if target_state != current_state and self.sql_editor_panel.is_dirty():
            prev_qname = self._sql_panel_query_name
            saved_tbox_meta = None
            if target_tbox is not None:
                saved_tbox_meta = (
                    str(target_tbox.get_property("box_key") or "") if hasattr(target_tbox, "get_property") else "",
                    str(target_tbox.get_property("box_type") or "") if hasattr(target_tbox, "get_property") else "",
                    str(target_tbox.get_property("query_owner") or "") if hasattr(target_tbox, "get_property") else "",
                )
            if not self._prompt_unsaved_sql_panel_changes():
                self._cancelled_sql_switch_in_event = True
                self._restore_query_node_selection(prev_qname)
                QTimer.singleShot(0, self._finish_cancelled_sql_switch)
                return
            # Saving may have rebuilt canvas topology (recreating TableBoxNodes)
            target_qname = self._get_single_selected_query_node_name()
            target_tbox = None if target_qname else self._get_single_selected_table_box_node()
            if target_tbox is None and saved_tbox_meta is not None:
                sb_key, sb_type, sb_owner = saved_tbox_meta
                for cand in self.graph.all_nodes():
                    if isinstance(cand, TableBoxNode) or getattr(cand, "type_", "") == "reporting.nodes.TableBoxNode":
                        ck = str(cand.get_property("box_key") or "") if hasattr(cand, "get_property") else ""
                        ct = str(cand.get_property("box_type") or "") if hasattr(cand, "get_property") else ""
                        co = str(cand.get_property("query_owner") or "") if hasattr(cand, "get_property") else ""
                        if (sb_key and ck == sb_key) or (ct == sb_type and co == sb_owner):
                            target_tbox = cand
                            self._restoring_node_selection = True
                            try:
                                cand.set_selected(True)
                            finally:
                                self._restoring_node_selection = False
                            break

        if target_qname:
            self._sql_panel_query_name = target_qname
            self._sql_panel_table_box_id = None
            qinfo = self._get_working_query(target_qname)
            sql_text = ""
            file_path = Path(qinfo.file_path) if (qinfo and qinfo.file_path) else None
            if file_path and file_path.exists():
                try:
                    sql_text = file_path.read_text(encoding="utf-8", errors="replace")
                except Exception as e:
                    logger.warning(f"Failed to read SQL file for '{target_qname}': {e}")
            self._record_sql_panel_disk_state(file_path, sql_text)
            self.sql_editor_panel.load_query(target_qname, sql_text)
            return

        if target_tbox is not None:
            self._sql_panel_query_name = None
            self._sql_panel_table_box_id = str(target_tbox.id)
            self._record_sql_panel_disk_state(None, "")
            spec = self._build_table_box_preview_spec(target_tbox)
            self.sql_editor_panel.show_table_box_preview(spec)
            return

        self._sql_panel_query_name = None
        self._sql_panel_table_box_id = None
        self._record_sql_panel_disk_state(None, "")
        self.sql_editor_panel.clear_query()

    def _on_sql_panel_dry_run_requested(self, query_name: str, sql_text: str) -> dict:
        """Run BigQuery Native Dry-Run validation on the active SQL editor contents."""
        if not hasattr(self, "sql_editor_panel"):
            return {}

        param_values = dict(self.flow_controller.parameter_defaults) if self.flow_controller else {}
        if hasattr(self, "param_overlay"):
            try:
                if hasattr(self.param_overlay, "refresh_calculated_dates"):
                    self.param_overlay.refresh_calculated_dates()
                param_values.update(self.param_overlay.get_parameter_values())
            except Exception:
                pass

        self.sql_editor_panel.set_dry_run_in_progress(True)
        QtWidgets.QApplication.processEvents()
        try:
            res = dry_run_bigquery_sql(sql_text, parameters=param_values)
        finally:
            self.sql_editor_panel.set_dry_run_in_progress(False)

        self.sql_editor_panel.show_dry_run_result(res)
        return res

    def _on_sql_panel_auto_save_requested(self, query_name: str, sql_text: str) -> bool:
        """Debounced auto-save handler for SqlEditorPanel when Auto-Save is enabled."""
        if not getattr(self, "auto_save_enabled", False) or not hasattr(self, "sql_editor_panel"):
            return False
        if not self.sql_editor_panel.is_dirty() or self.sql_editor_panel.has_external_conflict():
            return False
        if self._check_active_sql_file_external_changes():
            return False
        return self._on_sql_panel_save_requested(query_name, sql_text, is_auto_save=True)

    def _on_sql_panel_save_requested(
        self, query_name: str, sql_text: str, is_auto_save: bool = False
    ) -> bool:
        """Save SQL editor changes to disk and synchronize canvas topology & parameters."""
        if not query_name or not getattr(self, "_has_active_report", True):
            return False

        if hasattr(self, "sql_editor_panel"):
            self.sql_editor_panel.stop_auto_save_timer()

        qinfo = self._get_working_query(query_name)
        if not qinfo or not qinfo.file_path:
            if not is_auto_save:
                QMessageBox.warning(self, "Save Error", f"Could not locate SQL file for '{query_name}'.")
            return False

        file_path = Path(qinfo.file_path)
        editor_had_focus = bool(
            hasattr(self, "sql_editor_panel")
            and self.sql_editor_panel.editor.hasFocus()
        )
        selected_exec_names = [
            str(n.get_property("query_name") or n.name())
            for n in self._get_selected_query_nodes()
        ]
        was_selected_qname = self._get_single_selected_query_node_name()
        was_parsed = bool(getattr(qinfo, "is_parsed", False))
        old_tables = (list(qinfo.input_tables), list(qinfo.output_tables))
        old_csvs = list(qinfo.output_csv_tables)
        old_params = [p.name for p in qinfo.parameters]

        if self.app_controller and hasattr(self.app_controller, "watcher"):
            try:
                self.app_controller.watcher.suppress(file_path, duration_seconds=1.5)
            except Exception:
                pass

        try:
            file_path.write_text(sql_text, encoding="utf-8")
        except Exception as e:
            if is_auto_save:
                logger.warning(f"Auto-save SQL for '{query_name}' failed: {e}")
                if hasattr(self, "status_bar"):
                    self.status_bar.showMessage(f"Auto-save SQL failed: {e}", 4000)
            else:
                QMessageBox.critical(self, "Save SQL Error", f"Failed to write SQL file:\n{e}")
            return False

        qinfo.ensure_parsed(force=True)
        if qinfo.output_csv_tables:
            self.flow_controller.set_csv_filename(qinfo.name, ", ".join(qinfo.output_csv_tables))
        else:
            flow_csvs = self.flow_controller.get_csv_filenames()
            flow_csvs.pop(qinfo.name, None)

        final_sql = sql_text
        try:
            final_sql = file_path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            pass

        if hasattr(self, "sql_editor_panel") and self._sql_panel_query_name == query_name:
            self._record_sql_panel_disk_state(file_path, final_sql)
            self.sql_editor_panel.mark_saved(final_sql)

        new_tables = (list(qinfo.input_tables), list(qinfo.output_tables))
        new_csvs = list(qinfo.output_csv_tables)
        new_params = [p.name for p in qinfo.parameters]
        tables_changed = (not was_parsed) or (new_tables != old_tables) or (new_csvs != old_csvs)
        params_changed = new_params != old_params

        if params_changed or tables_changed:
            self._syncing_sql_topology = True
            try:
                if params_changed:
                    for node in self.graph.all_nodes():
                        if isinstance(node, QueryNode) or getattr(node, "type_", "") == "reporting.nodes.QueryNode":
                            n_qname = node.get_property("query_name") or node.name()
                            if n_qname == query_name:
                                node.set_parameters(qinfo.parameter_names)
                if tables_changed:
                    self._sync_graph_topology()
                    if len(selected_exec_names) > 1:
                        self._restoring_node_selection = True
                        try:
                            self.graph.clear_selection()
                            for node in self.graph.all_nodes():
                                if isinstance(node, (QueryNode, ImportCsvNode)) or getattr(node, "type_", "") in (
                                    "reporting.nodes.QueryNode",
                                    "reporting.nodes.ImportCsvNode",
                                ):
                                    nq = str(node.get_property("query_name") or node.name())
                                    if nq in selected_exec_names:
                                        node.set_selected(True)
                        finally:
                            self._restoring_node_selection = False
                    elif was_selected_qname:
                        self._restore_query_node_selection(was_selected_qname)
                elif params_changed:
                    self._refresh_parameter_overlay()
            finally:
                self._syncing_sql_topology = False

        if editor_had_focus and hasattr(self, "sql_editor_panel"):
            self.sql_editor_panel.editor.setFocus()

        if hasattr(self, "status_bar"):
            if is_auto_save:
                from datetime import datetime
                now_str = datetime.now().strftime("%H:%M:%S")
                self.status_bar.showMessage(f"Auto-saved SQL for '{query_name}' at {now_str}.", 3000)
            else:
                self.status_bar.showMessage(f"Saved SQL for '{query_name}'.", 3000)
        return True

    def _update_run_button_state(self) -> None:
        """Update Run Flow button label and SQL editor panel when canvas selection changes."""
        is_running = bool(hasattr(self, "execution_tab") and self.execution_tab.is_running())
        if hasattr(self, "sql_editor_panel"):
            self.sql_editor_panel.set_run_in_progress(is_running)

        if not hasattr(self, "run_flow_btn"):
            return
        if is_running:
            self.run_flow_btn.setEnabled(False)
            self.run_flow_btn.setText("⏳ Running...")
            return
        self.run_flow_btn.setEnabled(True)
        selected_nodes = self._get_selected_query_nodes()
        if selected_nodes:
            self.run_flow_btn.setText("▶ Run Selected")
            self.run_flow_btn.setToolTip("Execute only the selected queries/imports in dependency order (F5)")
        else:
            self.run_flow_btn.setText("▶ Run Flow")
            self.run_flow_btn.setToolTip("Execute process flow queries in dependency order (F5)")
        self._update_toolbar_overflow()
        self._sync_sql_panel_with_selection()

    def _on_sql_panel_run_requested(self, query_name: str) -> None:
        """Run the currently selected query node from the SQL editor panel's Run button."""
        if hasattr(self, "execution_tab") and self.execution_tab.is_running():
            self.status_bar.showMessage("A process flow is already running.", 3000)
            return
        if not self._prompt_unsaved_sql_before_run():
            return
        selected_nodes = self._get_selected_query_nodes()
        if not selected_nodes and query_name:
            self._restore_query_node_selection(query_name)
            selected_nodes = self._get_selected_query_nodes()
        if not selected_nodes:
            self.status_bar.showMessage("Please select a query node to run.", 4000)
            return
        self.run_selected_queries()

    def _on_run_flow_button_clicked(self) -> None:
        """Handler for toolbar Run button: runs selected if any are selected, else runs full flow."""
        if hasattr(self, "execution_tab") and self.execution_tab.is_running():
            return
        selected_nodes = self._get_selected_query_nodes()
        if selected_nodes:
            self.run_selected_queries()
        else:
            self._on_run_flow()

    def _on_group_play_clicked(self, node_id: str) -> None:
        """Handle clicking the Play (▶) button in a GroupBoxNode header."""
        target_group = None
        for n in self.graph.all_nodes():
            if n.id == node_id or (hasattr(n, "view") and getattr(n.view, "id", None) == node_id):
                target_group = n
                break
        if target_group is not None:
            self.run_group_nodes(target_group)

    def run_group_nodes(self, group_node: BaseNode) -> None:
        """Run all executable nodes (QueryNode and ImportCsvNode) located inside group_node in topological order."""
        if not group_node or not hasattr(group_node, "view") or not group_node.view:
            return

        group_id = getattr(group_node, "id", None)
        group_name = group_node.name()
        if not self._prompt_unsaved_sql_before_run():
            return

        live_group = next(
            (
                n for n in self.graph.all_nodes()
                if (isinstance(n, GroupBoxNode) or getattr(n, "type_", "") == "reporting.nodes.GroupBoxNode")
                and (n.id == group_id or n.name() == group_name)
            ),
            group_node,
        )
        if not live_group or not hasattr(live_group, "view") or not live_group.view:
            return

        contained_views = live_group.view.get_nodes(inc_intersects=False)
        contained_view_ids = {getattr(v, "id", None) for v in contained_views}
        exec_nodes_in_group = [
            n for n in self.graph.all_nodes()
            if (n.id in contained_view_ids or getattr(getattr(n, "view", None), "id", None) in contained_view_ids)
            and (
                isinstance(n, (QueryNode, ImportCsvNode))
                or getattr(n, "type_", "") in ("reporting.nodes.QueryNode", "reporting.nodes.ImportCsvNode")
            )
        ]

        if not exec_nodes_in_group:
            self.status_bar.showMessage(f"No executable nodes inside group '{live_group.name()}'.", 4000)
            return

        session_data = self.graph.serialize_session()
        node_order = self.flow_controller.get_node_execution_order(session_data)

        group_exec_ids = {n.id for n in exec_nodes_in_group}
        filtered_order = [item for item in node_order if item["id"] in group_exec_ids]
        if not filtered_order:
            group_exec_names = {n.name() for n in exec_nodes_in_group}
            filtered_order = [item for item in node_order if item["name"] in group_exec_names]

        self._execute_ordered_nodes(filtered_order, context_title=f"Group '{live_group.name()}'")

    def run_selected_queries(self) -> None:
        """Run only the currently selected query and import CSV nodes in topological dependency order."""
        if not self._prompt_unsaved_sql_before_run():
            return

        selected_nodes = self._get_selected_query_nodes()
        if not selected_nodes:
            self.status_bar.showMessage("Please select at least one query or import node to run.", 4000)
            return

        session_data = self.graph.serialize_session()
        node_order = self.flow_controller.get_node_execution_order(session_data)

        # Filter topological order to only include selected nodes
        selected_ids = {n.id for n in selected_nodes}
        filtered_order = [item for item in node_order if item["id"] in selected_ids]
        if not filtered_order:
            # Fallback by name if id match fails
            selected_names = {n.name() for n in selected_nodes}
            filtered_order = [item for item in node_order if item["name"] in selected_names]

        self._execute_ordered_nodes(filtered_order, context_title="Selected Queries")

    def run_from_query(self, start_node: BaseNode) -> None:
        """Run the flow onwards from start_node (inclusive), skipping prior nodes in topological order."""
        start_id = getattr(start_node, "id", None)
        start_name = start_node.name()
        if not self._prompt_unsaved_sql_before_run():
            return

        session_data = self.graph.serialize_session()
        node_order = self.flow_controller.get_node_execution_order(session_data)

        # Find start index in topological order
        start_idx = -1
        for idx, item in enumerate(node_order):
            if item["id"] == start_id or item["name"] == start_name:
                start_idx = idx
                break

        if start_idx == -1:
            self.status_bar.showMessage(f"Could not determine execution order for '{start_name}'.", 4000)
            return

        downstream_order = node_order[start_idx:]
        self._execute_ordered_nodes(downstream_order, context_title=f"Flow From '{start_name}'")

    def _on_run_flow(self) -> None:
        """Execute all CSV imports and queries in the process flow."""
        if not self._prompt_unsaved_sql_before_run():
            return
        session_data = self.graph.serialize_session()
        node_order = self.flow_controller.get_node_execution_order(session_data)
        self._execute_ordered_nodes(node_order, context_title=f"Process flow '{self.flow_controller.flow_name}'")

    def _execute_ordered_nodes(self, ordered_items: List[Dict[str, Any]], context_title: str = "Process Flow") -> None:
        """Execute the specified ordered list of nodes via FlowExecutionTab."""
        if hasattr(self, "execution_tab") and self.execution_tab.is_running():
            self.status_bar.showMessage("A process flow is already running.", 3000)
            return

        if not ordered_items:
            self.status_bar.showMessage("There are no queries or file imports to run.", 4000)
            return

        if not self._prompt_unsaved_sql_before_run():
            return

        # If auto-save is enabled and there are pending modifications, save before running
        if getattr(self, "auto_save_enabled", False) and getattr(self, "_is_dirty", False):
            try:
                self._on_save(show_popup=False)
            except Exception as e:
                logger.debug(f"Auto-save prior to running flow encountered error: {e}")

        # Consolidate parameters from parameter overlay directly with fresh date recalculation
        param_values = dict(self.flow_controller.parameter_defaults)
        filename_date = ""
        if hasattr(self, "param_overlay"):
            if hasattr(self.param_overlay, "refresh_calculated_dates"):
                self.param_overlay.refresh_calculated_dates()
            overlay_vals = self.param_overlay.get_parameter_values()
            param_values.update(overlay_vals)
            self.flow_controller.parameter_defaults.update(param_values)
            filename_date = self.param_overlay.get_filename_date()
        if not filename_date:
            sel_param = self.flow_controller.get_selected_filename_date_param()
            if sel_param and sel_param in param_values:
                filename_date = param_values[sel_param]
            else:
                for k, v in param_values.items():
                    if any(token in k.lower() for token in ("date", "dt", "day", "month", "year")):
                        filename_date = v
                        break

        outputs_dir = self.report.folder_path / "outputs"
        outputs_dir.mkdir(parents=True, exist_ok=True)
        csv_map = self.flow_controller.get_csv_filenames()

        steps = []
        for item in ordered_items:
            ntype = item.get("type")
            nid = item.get("id")
            nname = item.get("name")
            if ntype == "import_csv":
                inode = next((n for n in self.graph.all_nodes() if n.id == nid or n.name() == nname), None)
                imp_items = inode.get_imports() if (inode and hasattr(inode, "get_imports")) else []
                steps.append({
                    "type": "import_csv",
                    "id": nid,
                    "name": nname or "Import Files",
                    "items": imp_items,
                })
            elif ntype == "query":
                qinfo = self.report.get_query(nname)
                steps.append({
                    "type": "query",
                    "id": nid,
                    "name": nname,
                    "file_path": qinfo.file_path if qinfo else None,
                })

        if hasattr(self, "execution_tab"):
            self.execution_tab.execute_steps(
                steps=steps,
                report_folder=self.report.folder_path,
                report_name=self.report.name,
                flow_name=self.flow_controller.flow_name,
                param_values=param_values,
                filename_date=filename_date,
                csv_map=csv_map,
                outputs_dir=outputs_dir,
                context_title=context_title,
                repo=self.app_controller.repo if self.app_controller else None,
                lan_output_folder=self.flow_controller.get_lan_output_folder(),
                preview_cache=getattr(self, "result_preview_cache", None),
                preview_row_limit=self._get_preview_row_limit(),
            )

    def _on_open_logs(self, filter_node: Optional[str] = None) -> None:
        """Open the rich execution log viewer window."""
        if not self.app_controller or not self.app_controller.repo:
            QMessageBox.warning(self, "Logs Unavailable", "Database repository is not available.")
            return

        from reporting_app.presentation.log_viewer_dialog import LogViewerDialog
        dlg = LogViewerDialog(
            repo=self.app_controller.repo,
            report_name=self.report.name,
            flow_name=self.flow_controller.flow_name,
            filter_node=filter_node,
            parent=self,
        )
        dlg.exec()

    def _on_open_report_folder(self) -> None:
        """Open the active report folder in the native file browser."""
        if not self.report or not self.report.folder_path or not self.report.folder_path.exists():
            QMessageBox.information(self, "No Report Folder", "The report folder does not exist.")
            return

        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        folder_url = QUrl.fromLocalFile(str(self.report.folder_path.resolve()))
        opened = QDesktopServices.openUrl(folder_url)
        if not opened:
            import os, platform, subprocess
            sys_name = platform.system()
            path_str = str(self.report.folder_path.resolve())
            try:
                if sys_name == "Windows":
                    os.startfile(path_str)
                elif sys_name == "Darwin":
                    subprocess.Popen(["open", path_str])
                else:
                    subprocess.Popen(["xdg-open", path_str])
            except Exception as e:
                logger.error(f"Failed to open report folder: {e}")

    # Left panel query management callbacks
    def _on_query_added(self, query_name: str) -> None:
        if self.app_controller:
            qinfo = self.app_controller.add_query(query_name)
            self.report = self.app_controller.active_report or self.report
            self._refresh_left_queries()

    def _on_query_removed(self, query_name: str) -> None:
        if self.app_controller:
            if hasattr(self, "sql_editor_panel") and self._sql_panel_query_name == query_name:
                self._sql_panel_query_name = None
                self.sql_editor_panel.clear_query()
            self.app_controller.remove_query(query_name)
            self.report = self.app_controller.active_report or self.report
            self._refresh_left_queries()
            nodes_to_remove = [
                n for n in self.graph.all_nodes()
                if n.name() == query_name or n.name().startswith(f"{query_name} [")
            ]
            if nodes_to_remove:
                self.graph.delete_nodes(nodes_to_remove)
            self._sync_graph_topology()

    def _on_query_renamed(self, old_name: str, new_name: str) -> None:
        self._is_renaming_query = True
        try:
            # Track pending rename (chain if previously renamed: orig -> intermediate -> new)
            orig_name = old_name
            for k, v in list(self._pending_query_renames.items()):
                if v == old_name:
                    orig_name = k
                    break
            if orig_name == new_name:
                self._pending_query_renames.pop(orig_name, None)
            else:
                self._pending_query_renames[orig_name] = new_name

            if hasattr(self, "sql_editor_panel") and self._sql_panel_query_name == old_name:
                self._sql_panel_query_name = new_name
                self.sql_editor_panel.rename_current_query(new_name)

            # 1. Immediately update the left panel to reflect the new name
            self._refresh_left_queries()

            # 3. Update flow_controller references in memory
            if self.flow_controller:
                self.flow_controller.rename_query(old_name, new_name)

            # 4. Update existing positions map
            if old_name in self._node_positions:
                self._node_positions[new_name] = self._node_positions.pop(old_name)
            for suffix in ("[Out]", "[CSV]", "[In]", "[Convergence]"):
                old_key = f"{old_name} {suffix}"
                new_key = f"{new_name} {suffix}"
                if old_key in self._node_positions:
                    self._node_positions[new_key] = self._node_positions.pop(old_key)

            # 5. Update live nodes on canvas (names and custom properties)
            for n in self.graph.all_nodes():
                curr_qname = n.get_property("query_name")
                if n.name() == old_name or curr_qname == old_name or n.name() == new_name:
                    n.set_name(new_name)
                    n.set_property("query_name", new_name)
                    qinfo = self._get_working_query(new_name)
                    if qinfo and qinfo.file_path:
                        n.set_property("query_path", str(qinfo.file_path.resolve()))
                elif n.name().startswith(f"{old_name} ["):
                    suffix = n.name()[len(old_name):]
                    n.set_name(f"{new_name}{suffix}")
                    if n.get_property("query_owner") == old_name:
                        n.set_property("query_owner", new_name)
                    if isinstance(n, TableBoxNode) or getattr(n, "type_", "") == "reporting.nodes.TableBoxNode":
                        n.set_property("box_key", f"{new_name}{suffix}")

            # 6. Re-sync graph topology to preserve all connections and table boxes
            self._sync_graph_topology()

            # 7. Mark flow as dirty and schedule save
            self._mark_dirty_and_schedule_save()
        finally:
            self._is_renaming_query = False

    def _handle_query_drop(self, query_name: str, scene_x: float, scene_y: float) -> None:
        """Add dropped query node at scene position with deduplication."""
        import time
        now = time.time()
        last_info = getattr(self, "_last_drop_info", None)
        if last_info and last_info[0] == query_name and (now - getattr(self, "_last_drop_time", 0) < 0.8):
            return
        self._last_drop_info = (query_name, round(scene_x, -1), round(scene_y, -1))
        self._last_drop_time = now

        self.add_query_to_canvas(query_name, pos=(scene_x, scene_y))

    def _on_graph_data_dropped(self, mimedata, pos) -> None:
        """Handle fallback drop notification emitted by NodeGraph."""
        query_name = ""
        if mimedata.hasFormat("application/x-query-name"):
            query_name = bytes(mimedata.data("application/x-query-name")).decode("utf-8")
        elif mimedata.hasText():
            text = mimedata.text().strip()
            if text.startswith("query:"):
                query_name = text[len("query:"):].strip()
            elif self.report.get_query(text):
                query_name = text

        if query_name:
            scene_x = pos.x() if hasattr(pos, "x") else 0
            scene_y = pos.y() if hasattr(pos, "y") else 0
            self._handle_query_drop(query_name, scene_x, scene_y)

    # Drag and Drop handling on the NodeGraph viewer
    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        try:
            viewer = self.graph.viewer()
        except RuntimeError:
            return False

        viewport = viewer.viewport() if hasattr(viewer, "viewport") else None
        if watched in (getattr(self, "toolbar", None), getattr(self, "canvas_panel", None)):
            if event.type() == QEvent.Resize:
                self._update_toolbar_overflow()
            return super().eventFilter(watched, event)

        target_widgets = {viewer, viewport, getattr(self, "graph_widget", None)} - {None}
        if watched in target_widgets:
            # Synchronize modifier keys with the actual OS state to prevent stuck modifiers
            if event.type() in (
                QEvent.MouseMove,
                QEvent.MouseButtonPress,
                QEvent.MouseButtonRelease,
                QEvent.Enter,
            ):
                mods = QtWidgets.QApplication.keyboardModifiers()
                has_ctrl = bool(mods & Qt.ControlModifier)
                has_shift = bool(mods & Qt.ShiftModifier)
                has_alt = bool(mods & Qt.AltModifier)

                # In standard UI conventions, Ctrl is used for multi-selecting / extending selection.
                # In NodeGraphQt, SHIFT_state enables multi-select / extend selection, while CTRL_state
                # is hardcoded to deselect nodes. We map Ctrl to multi-select behavior (SHIFT_state)
                # so Ctrl+Drag and Ctrl+Click multi-selects rather than deselecting.
                viewer.SHIFT_state = has_shift or has_ctrl
                viewer.CTRL_state = False
                viewer.ALT_state = has_alt

            elif event.type() in (QEvent.FocusOut, QEvent.Leave, QEvent.WindowDeactivate):
                if hasattr(viewer, "clear_key_state"):
                    viewer.clear_key_state()
                else:
                    viewer.CTRL_state = False
                    viewer.SHIFT_state = False
                    viewer.ALT_state = False

            elif event.type() == QEvent.KeyRelease:
                key = event.key()
                if key in (Qt.Key_Control, Qt.Key_Shift, Qt.Key_Alt):
                    mods = QtWidgets.QApplication.keyboardModifiers()
                    has_ctrl = bool(mods & Qt.ControlModifier)
                    has_shift = bool(mods & Qt.ShiftModifier)
                    has_alt = bool(mods & Qt.AltModifier)
                    viewer.SHIFT_state = has_shift or has_ctrl
                    viewer.CTRL_state = False
                    viewer.ALT_state = has_alt

            if event.type() == QEvent.Resize:
                if hasattr(self, "param_overlay"):
                    self.param_overlay.move(14, 14)
                    self.param_overlay.raise_()
            elif event.type() == QEvent.KeyPress:
                key = event.key()
                if key in (Qt.Key_Control, Qt.Key_Shift, Qt.Key_Alt):
                    mods = QtWidgets.QApplication.keyboardModifiers()
                    has_ctrl = bool(mods & Qt.ControlModifier) or (key == Qt.Key_Control)
                    has_shift = bool(mods & Qt.ShiftModifier) or (key == Qt.Key_Shift)
                    has_alt = bool(mods & Qt.AltModifier) or (key == Qt.Key_Alt)
                    viewer.SHIFT_state = has_shift or has_ctrl
                    viewer.CTRL_state = False
                    viewer.ALT_state = has_alt

                # Do not intercept typing if focus is on a text editor / line edit or in-scene text editing
                focus_w = QtWidgets.QApplication.focusWidget()
                if isinstance(focus_w, (QLineEdit, QTextEdit, QPlainTextEdit)):
                    return super().eventFilter(watched, event)

                scene = viewer.scene() if hasattr(viewer, "scene") else None
                if scene:
                    focus_item = scene.focusItem()
                    if isinstance(focus_item, (QtWidgets.QGraphicsTextItem, QtWidgets.QGraphicsProxyWidget)):
                        return super().eventFilter(watched, event)
                    # Also check if any node's text item is currently in edit mode
                    for node_item in scene.items():
                        text_item = getattr(node_item, "_text_item", None)
                        if text_item and (text_item.textInteractionFlags() & Qt.TextEditable):
                            return super().eventFilter(watched, event)
                        _body_item = getattr(node_item, "_body_item", None)
                        if _body_item and (getattr(_body_item, "_is_editing", False) or (_body_item.textInteractionFlags() & Qt.TextEditable)):
                            return super().eventFilter(watched, event)

                if key == Qt.Key_Escape:
                    if getattr(viewer, "_LIVE_PIPE", None) and viewer._LIVE_PIPE.isVisible():
                        viewer.end_live_connection()
                        return True
                elif key == Qt.Key_Delete:
                    self._on_delete_selected()
                    return True
                elif key == Qt.Key_F5:
                    self._on_run_flow_button_clicked()
                    return True
                elif key == Qt.Key_Q:
                    cursor_pos = viewer.mapFromGlobal(QCursor.pos())
                    scene_pos = viewer.mapToScene(cursor_pos)
                    self._on_create_query_at_pos(scene_pos)
                    return True
                elif key == Qt.Key_I:
                    cursor_pos = viewer.mapFromGlobal(QCursor.pos())
                    scene_pos = viewer.mapToScene(cursor_pos)
                    self._on_add_import_csv(pos=(scene_pos.x(), scene_pos.y()))
                    return True
                elif key == Qt.Key_G:
                    cursor_pos = viewer.mapFromGlobal(QCursor.pos())
                    scene_pos = viewer.mapToScene(cursor_pos)
                    self._on_add_group_box(pos=(scene_pos.x(), scene_pos.y()))
                    return True
                elif key == Qt.Key_N:
                    cursor_pos = viewer.mapFromGlobal(QCursor.pos())
                    scene_pos = viewer.mapToScene(cursor_pos)
                    self._on_add_note(pos=(scene_pos.x(), scene_pos.y()))
                    return True
                elif key == Qt.Key_H:
                    self._auto_layout("horizontal")
                    return True
                elif key == Qt.Key_V:
                    self._auto_layout("vertical")
                    return True
                elif key == Qt.Key_F:
                    self._fit_graph_to_canvas()
                    return True
                elif key == Qt.Key_D:
                    self._on_deselect_all()
                    return True
                elif key == Qt.Key_E:
                    selected = self._get_selected_query_nodes()
                    if selected:
                        self._on_node_double_clicked(selected[0])
                        return True
            elif event.type() in (QEvent.DragEnter, QEvent.DragMove):
                mime = event.mimeData()
                if (
                    mime.hasFormat("application/x-query-name")
                    or (mime.hasText() and mime.text().startswith("query:"))
                    or (mime.hasText() and self.report.get_query(mime.text().strip()) is not None)
                ):
                    event.acceptProposedAction()
                    return True
            elif event.type() == QEvent.Drop:
                mime = event.mimeData()
                query_name = ""
                if mime.hasFormat("application/x-query-name"):
                    query_name = bytes(mime.data("application/x-query-name")).decode("utf-8")
                elif mime.hasText():
                    text = mime.text().strip()
                    if text.startswith("query:"):
                        query_name = text[len("query:"):].strip()
                    elif self.report.get_query(text):
                        query_name = text

                if query_name:
                    local_pt = event.position().toPoint() if hasattr(event, "position") else event.pos()
                    vp = viewport if viewport else viewer
                    if watched != vp and hasattr(vp, "mapFrom"):
                        vp_pos = vp.mapFrom(watched, local_pt)
                    else:
                        vp_pos = local_pt
                    scene_pos = viewer.mapToScene(vp_pos)
                    self._handle_query_drop(query_name, scene_pos.x(), scene_pos.y())
                    event.acceptProposedAction()
                    return True

        elif watched is self:
            if event.type() == QEvent.WindowActivate:
                if (
                    not getattr(self, "_is_closing", False)
                    and not getattr(self, "_prompting_sql_save", False)
                ):
                    self._check_active_sql_file_external_changes()
            elif event.type() in (QEvent.WindowDeactivate, QEvent.FocusOut):
                if hasattr(viewer, "clear_key_state"):
                    viewer.clear_key_state()
                else:
                    viewer.CTRL_state = False
                    viewer.SHIFT_state = False
                    viewer.ALT_state = False

        return super().eventFilter(watched, event)
