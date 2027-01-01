"""Theme-aware Matplotlib canvases with CJK font fallback for cost and scheduling visualizations."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

from PySide6.QtWidgets import QVBoxLayout, QWidget

from mfg_quote.gui.styles import ThemePalette, get_theme_palette
from mfg_quote.models import ProjectAnalysisResult

logger = logging.getLogger(__name__)

_ACTIVE_CHART_FONT: Optional[str] = None

_CJK_FONT_CANDIDATES: tuple[str, ...] = (
    "Microsoft YaHei",
    "SimHei",
    "PingFang SC",
    "Hiragino Sans GB",
    "Noto Sans CJK SC",
    "Source Han Sans SC",
    "WenQuanYi Micro Hei",
)

_CJK_FONT_FILE_CANDIDATES: tuple[str, ...] = (
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    r"C:\Windows\Fonts\simsun.ttc",
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
)


def _configure_matplotlib_cjk_font(force: bool = False) -> str:
    """Lazily resolve and register an available CJK sans-serif font (plus bold YaHei) with DejaVu Sans fallback."""
    global _ACTIVE_CHART_FONT
    if _ACTIVE_CHART_FONT is not None and not force:
        return _ACTIVE_CHART_FONT

    import matplotlib
    from matplotlib import font_manager as fm

    chosen: Optional[str] = None

    indexed_by_name: dict[str, list[str]] = {}
    for entry in fm.fontManager.ttflist:
        indexed_by_name.setdefault(entry.name, []).append(entry.fname)

    for candidate in _CJK_FONT_CANDIDATES:
        fnames = indexed_by_name.get(candidate)
        if fnames and any(Path(fn).is_file() for fn in fnames):
            chosen = candidate
            break

    if chosen is None:
        for raw_path in _CJK_FONT_FILE_CANDIDATES:
            fp = Path(raw_path)
            if not fp.is_file():
                continue
            try:
                fm.fontManager.addfont(str(fp))
                font_name = fm.FontProperties(fname=str(fp)).get_name()
            except (OSError, RuntimeError, ValueError) as exc:
                logger.warning("Failed to register CJK font file %s: %s", fp, exc)
                continue
            if font_name:
                chosen = font_name
                indexed_by_name.setdefault(font_name, []).append(str(fp))
                break

    if chosen == "Microsoft YaHei":
        bold_fp = Path(r"C:\Windows\Fonts\msyhbd.ttc")
        if bold_fp.is_file():
            existing_lower = {str(Path(fn)).lower() for fn in indexed_by_name.get(chosen, [])}
            if str(bold_fp).lower() not in existing_lower:
                try:
                    fm.fontManager.addfont(str(bold_fp))
                except (OSError, RuntimeError, ValueError) as exc:
                    logger.warning("Failed to register CJK bold font file %s: %s", bold_fp, exc)

    if chosen is None:
        logger.warning("No CJK font found for Matplotlib charts; falling back to DejaVu Sans.")
        sans_serif = ["DejaVu Sans"]
    elif chosen == "DejaVu Sans":
        sans_serif = ["DejaVu Sans"]
    else:
        sans_serif = [chosen, "DejaVu Sans"]

    matplotlib.rcParams["font.sans-serif"] = sans_serif
    matplotlib.rcParams["axes.unicode_minus"] = False
    _ACTIVE_CHART_FONT = sans_serif[0]
    return _ACTIVE_CHART_FONT


def _style_axes(ax, palette: ThemePalette) -> None:
    ax.set_facecolor(palette.chart_ax_bg)
    ax.tick_params(colors=palette.text, labelsize=9)
    for spine in ax.spines.values():
        spine.set_color(palette.chart_grid)
    ax.xaxis.label.set_color(palette.text_muted)
    ax.yaxis.label.set_color(palette.text_muted)
    ax.title.set_color(palette.text)
    ax.grid(True, linestyle="--", alpha=0.45 if palette.is_light else 0.35, color=palette.chart_grid)


class CostAnalysisChartsWidget(QWidget):
    """Dual theme-aware chart: cost breakdown by element + original reference vs calculated quote."""

    def __init__(
        self,
        parent: QWidget | None = None,
        palette: Optional[ThemePalette] = None,
    ) -> None:
        super().__init__(parent)
        self._palette: ThemePalette = palette or get_theme_palette("dark_cad")
        self._last_result: Optional[ProjectAnalysisResult] = None
        self._figure = None
        self._canvas = None
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)

    def _ensure_canvas(self) -> None:
        if self._canvas is not None:
            return
        _configure_matplotlib_cjk_font()
        from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
        from matplotlib.figure import Figure

        self._figure = Figure(figsize=(11, 3.6), dpi=100, facecolor=self._palette.chart_fig_bg)
        self._canvas = FigureCanvasQTAgg(self._figure)
        self._layout.addWidget(self._canvas)

    @property
    def figure(self):
        self._ensure_canvas()
        return self._figure

    @property
    def canvas(self):
        self._ensure_canvas()
        return self._canvas

    def apply_theme(self, palette: ThemePalette) -> None:
        """Update figure/axes colors and redraw with active theme palette."""
        self._palette = palette
        if self._canvas is None:
            return
        self._figure.set_facecolor(palette.chart_fig_bg)
        if self._last_result is not None:
            self.update_chart(self._last_result)
        else:
            self._canvas.draw_idle()

    def update_chart(self, result: ProjectAnalysisResult) -> None:
        self._ensure_canvas()
        self._last_result = result
        p = self._palette
        self.figure.set_facecolor(p.chart_fig_bg)
        self.figure.clear()
        ax_left = self.figure.add_subplot(1, 2, 1)
        ax_right = self.figure.add_subplot(1, 2, 2)
        _style_axes(ax_left, p)
        _style_axes(ax_right, p)

        labels = [
            "机加工费",
            "原材料/焊辅",
            "外购标准件",
            "铆焊费",
            "外协热处理",
            "外协表面处理",
            "整机装配",
        ]
        values = [
            result.total_machining_cost,
            result.total_material_cost,
            result.purchased_cost,
            result.total_welding_cost,
            result.total_heat_treat_cost,
            result.total_surface_treat_cost,
            result.final_assembly_cost,
        ]
        colors = (
            ["#2563eb", "#059669", "#7c3aed", "#d97706", "#dc2626", "#db2777", "#0891b2"]
            if p.is_light
            else ["#3b82f6", "#10b981", "#8b5cf6", "#f59e0b", "#ef4444", "#ec4899", "#06b6d4"]
        )
        if result.total_extra_cost > 0:
            labels.append("其他/工装费")
            values.append(result.total_extra_cost)
            colors.append("#ca8a04" if p.is_light else "#eab308")

        y_pos = list(range(len(labels)))
        bars = ax_left.barh(y_pos, values, color=colors, height=0.62, edgecolor="none")
        ax_left.set_yticks(y_pos)
        ax_left.set_yticklabels(labels)
        ax_left.invert_yaxis()
        ax_left.set_xlabel("金额 (RMB)")
        ax_left.set_title("直接制造成本构成明细", fontsize=10, fontweight="bold", pad=6)

        max_v = max(values) if values else 1.0
        ax_left.set_xlim(0, max_v * 1.24 if max_v > 0 else 10.0)
        for bar, val in zip(bars, values):
            ax_left.text(
                val + max_v * 0.015,
                bar.get_y() + bar.get_height() / 2.0,
                f"¥{val:,.0f}",
                va="center",
                ha="left",
                color=p.text,
                fontsize=8.5,
            )

        cmp_labels = [
            "原表参考\n(Z25-20)",
            "自制件核算\n总成本",
            "直接制造\n总成本",
            "最终含税\n总报价" if result.rates.include_vat else "最终未税\n总报价",
        ]
        cmp_vals = [
            result.orig_bom_reported_total,
            result.self_made_cost,
            result.direct_cost_subtotal,
            result.grand_total_quote,
        ]
        cmp_colors = (
            ["#64748b", "#2563eb", "#059669", "#6d28d9"]
            if p.is_light
            else ["#64748b", "#3b82f6", "#10b981", "#7c3aed"]
        )
        x_pos = list(range(len(cmp_labels)))
        c_bars = ax_right.bar(x_pos, cmp_vals, color=cmp_colors, width=0.52)
        ax_right.set_xticks(x_pos)
        ax_right.set_xticklabels(cmp_labels, fontsize=8.5)
        ax_right.set_ylabel("金额 (RMB)")
        ax_right.set_title("原表参考 vs 核算成本与商业报价对比", fontsize=10, fontweight="bold", pad=6)
        max_c = max(cmp_vals) if cmp_vals else 1.0
        ax_right.set_ylim(0, max_c * 1.18 if max_c > 0 else 10.0)
        for bar, val in zip(c_bars, cmp_vals):
            ax_right.text(
                bar.get_x() + bar.get_width() / 2.0,
                val + max_c * 0.02,
                f"¥{val:,.0f}",
                ha="center",
                va="bottom",
                color=p.text,
                fontsize=8.5,
                fontweight="bold",
            )

        self.figure.tight_layout(pad=1.1, w_pad=1.5)
        self.figure.subplots_adjust(bottom=0.22)
        self.canvas.draw()


class ScheduleChartsWidget(QWidget):
    """Dual theme-aware chart: 8-workcenter load days (bottleneck highlighted) + 5-stage critical path Gantt."""

    def __init__(
        self,
        parent: QWidget | None = None,
        palette: Optional[ThemePalette] = None,
    ) -> None:
        super().__init__(parent)
        self._palette: ThemePalette = palette or get_theme_palette("dark_cad")
        self._last_result: Optional[ProjectAnalysisResult] = None
        self._figure = None
        self._canvas = None
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)

    def _ensure_canvas(self) -> None:
        if self._canvas is not None:
            return
        _configure_matplotlib_cjk_font()
        from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
        from matplotlib.figure import Figure

        self._figure = Figure(figsize=(11, 3.8), dpi=100, facecolor=self._palette.chart_fig_bg)
        self._canvas = FigureCanvasQTAgg(self._figure)
        self._layout.addWidget(self._canvas)

    @property
    def figure(self):
        self._ensure_canvas()
        return self._figure

    @property
    def canvas(self):
        self._ensure_canvas()
        return self._canvas

    def apply_theme(self, palette: ThemePalette) -> None:
        """Update figure/axes colors and redraw with active theme palette."""
        self._palette = palette
        if self._canvas is None:
            return
        self._figure.set_facecolor(palette.chart_fig_bg)
        if self._last_result is not None:
            self.update_chart(self._last_result)
        else:
            self._canvas.draw_idle()

    def update_chart(self, result: ProjectAnalysisResult) -> None:
        self._ensure_canvas()
        self._last_result = result
        p = self._palette
        self.figure.set_facecolor(p.chart_fig_bg)
        self.figure.clear()
        ax_wc = self.figure.add_subplot(1, 2, 1)
        ax_gantt = self.figure.add_subplot(1, 2, 2)
        _style_axes(ax_wc, p)
        _style_axes(ax_gantt, p)

        wc_names = [w.workcenter for w in result.workcenter_loads]
        load_days = [w.load_days for w in result.workcenter_loads]
        bottleneck_bar = "#dc2626" if p.is_light else "#ef4444"
        normal_bar = "#2563eb" if p.is_light else "#3b82f6"
        wc_colors = [bottleneck_bar if w.is_bottleneck else normal_bar for w in result.workcenter_loads]
        y_wc = list(range(len(wc_names)))
        bars = ax_wc.barh(y_wc, load_days, color=wc_colors, height=0.6)
        ax_wc.set_yticks(y_wc)
        ax_wc.set_yticklabels(wc_names, fontsize=9)
        ax_wc.invert_yaxis()
        ax_wc.set_xlabel("有效负荷天数 (工作日)")
        ax_wc.set_title(
            f"8大工种负荷分布（瓶颈：{result.bottleneck_workcenter}）",
            fontsize=11,
            fontweight="bold",
            pad=8,
        )
        max_ld = max(load_days) if load_days else 1.0
        ax_wc.set_xlim(0, max_ld * 1.32 if max_ld > 0 else 5.0)
        for bar, w in zip(bars, result.workcenter_loads):
            tag = " [瓶颈]" if w.is_bottleneck else ""
            ax_wc.text(
                w.load_days + max_ld * 0.02,
                bar.get_y() + bar.get_height() / 2.0,
                f"{w.load_days:.1f}天 ({w.total_hours:.0f}h){tag}",
                va="center",
                ha="left",
                color=p.kpi_danger_fg if w.is_bottleneck else p.text,
                fontsize=8.3,
                fontweight="bold" if w.is_bottleneck else "normal",
            )

        stages = result.schedule_stages
        s_labels = [f"阶段{s.stage_no}\n{s.name.split('：', 1)[-1]}" for s in stages]
        y_st = list(range(len(stages)))
        crit_bar = "#ea580c" if p.is_light else "#f97316"
        noncrit_bar = "#0284c7" if p.is_light else "#0ea5e9"
        s_colors = [crit_bar if s.is_critical else noncrit_bar for s in stages]
        bar_edge = p.border_strong if p.is_light else "#e2e8f0"
        for idx, st in enumerate(stages):
            ax_gantt.barh(
                idx,
                st.duration_days,
                left=st.start_day,
                height=0.54,
                color=s_colors[idx],
                edgecolor=bar_edge,
                linewidth=0.6,
            )
            ax_gantt.text(
                st.end_day + max(result.total_working_days * 0.015, 0.3),
                idx,
                f"D{st.start_day:.1f}~D{st.end_day:.1f} ({st.duration_days:.1f}d)",
                va="center",
                ha="left",
                color=p.text,
                fontsize=8.2,
            )
        ax_gantt.set_yticks(y_st)
        ax_gantt.set_yticklabels(s_labels, fontsize=8.5)
        ax_gantt.invert_yaxis()
        ax_gantt.set_xlabel("生产进度 (工作日)")
        ax_gantt.set_xlim(0, max(result.total_working_days * 1.32, 10.0))
        ax_gantt.set_title(
            f"五阶段关键路径甘特图（共 {result.total_working_days:.1f} 工作日 / {result.total_calendar_days} 日历天）",
            fontsize=10.5,
            fontweight="bold",
            pad=8,
        )

        self.figure.tight_layout(pad=1.6)
        self.canvas.draw()
