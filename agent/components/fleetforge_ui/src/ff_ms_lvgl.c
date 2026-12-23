#include "ff_ms_display.h"

#include <stdint.h>
#include <stdio.h>
#include <string.h>

#if defined(CONFIG_MS_ENABLE_LVGL) || defined(FF_MS_HOST_LVGL_STUB)

static void format_header(lv_obj_t *parent, const ms_surface_t *surface, bool stale,
                          const ms_display_cfg_t *cfg, ms_lvgl_ui_t *ui)
{
    lv_obj_t *hdr = lv_obj_create(parent);
    lv_obj_set_size(hdr, cfg->width > 16u ? (int32_t)(cfg->width - 16u) : (int32_t)cfg->width, 52);
    lv_obj_set_flex_flow(hdr, LV_FLEX_FLOW_ROW);
    lv_obj_set_style_pad_all(hdr, 6, 0);

    lv_obj_t *title_lbl = lv_label_create(hdr);
    lv_label_set_text(title_lbl, surface->title);
    if (cfg->title_font != NULL) {
        lv_obj_set_style_text_font(title_lbl, cfg->title_font, 0);
    }

    if (surface->subtitle[0] != '\0') {
        lv_obj_t *sub_lbl = lv_label_create(hdr);
        lv_label_set_text(sub_lbl, surface->subtitle);
        if (cfg->meta_font != NULL) {
            lv_obj_set_style_text_font(sub_lbl, cfg->meta_font, 0);
        }
    }

    if (stale) {
        ui->stale_badge = lv_label_create(hdr);
        lv_label_set_text(ui->stale_badge, "STALE");
    }
    if (surface->ui_readonly) {
        ui->ro_badge = lv_label_create(hdr);
        lv_label_set_text(ui->ro_badge, "RO");
    }
}

#ifndef CONFIG_MS_TARGET_LCD

static void format_eink_spark(const ms_block_t *blk, char *out, size_t cap)
{
    static const char k_bars[5] = {'.', '_', '-', '=', '#'};
    if (cap < 2u || blk->spark_len == 0u) {
        if (cap > 0u) out[0] = '\0';
        return;
    }
    int32_t min_v = blk->spark[0];
    int32_t max_v = blk->spark[0];
    for (uint8_t i = 1u; i < blk->spark_len; i++) {
        if (blk->spark[i] < min_v) min_v = blk->spark[i];
        if (blk->spark[i] > max_v) max_v = blk->spark[i];
    }
    int64_t span = (int64_t)max_v - (int64_t)min_v;
    size_t pos = 0u;
    for (uint8_t i = 0u; i < blk->spark_len && pos + 1u < cap; i++) {
        size_t level = 2u;
        if (span > 0) {
            int64_t scaled = (((int64_t)blk->spark[i] - (int64_t)min_v) * 4LL) / span;
            if (scaled < 0) scaled = 0;
            if (scaled > 4) scaled = 4;
            level = (size_t)scaled;
        }
        out[pos++] = k_bars[level];
    }
    out[pos] = '\0';
}

static void render_block_eink(lv_obj_t *parent, const ms_surface_t *surface, uint8_t idx,
                              const ms_display_cfg_t *cfg, ms_lvgl_ui_t *ui)
{
    const ms_block_t *blk = &surface->blocks[idx];
    lv_obj_t *item = lv_obj_create(parent);
    lv_obj_set_size(item, cfg->width > 24u ? (int32_t)(cfg->width - 24u) : (int32_t)cfg->width, 40);
    lv_obj_set_flex_flow(item, LV_FLEX_FLOW_ROW);
    lv_obj_set_style_pad_all(item, 4, 0);
    lv_obj_set_style_bg_color(item, lv_color_white(), 0);
    lv_obj_set_style_bg_opa(item, LV_OPA_COVER, 0);
    lv_obj_set_style_border_width(item, 1, 0);
    lv_obj_set_style_border_color(item, lv_color_black(), 0);

    lv_obj_t *lbl = lv_label_create(item);
    lv_obj_set_style_text_color(lbl, lv_color_black(), 0);
    if (cfg->body_font != NULL) {
        lv_obj_set_style_text_font(lbl, cfg->body_font, 0);
    }

    if (blk->kind == MS_BLOCK_ROW) {
        lv_label_set_text_fmt(lbl, "%s %s", blk->checked ? "[x]" : "[ ]", blk->label);
    } else if (blk->kind == MS_BLOCK_METRIC) {
        char spark_txt[MS_MAX_SPARK + 1];
        format_eink_spark(blk, spark_txt, sizeof(spark_txt));
        if (spark_txt[0] != '\0') {
            lv_label_set_text_fmt(lbl, "%s: %s [%s]", blk->label, blk->value, spark_txt);
        } else {
            lv_label_set_text_fmt(lbl, "%s: %s", blk->label, blk->value);
        }
    } else {
        lv_label_set_text_fmt(lbl, "%s: %s", blk->label, blk->value);
    }

    if (blk->meta[0] != '\0') {
        lv_obj_t *meta_lbl = lv_label_create(item);
        lv_label_set_text(meta_lbl, blk->meta);
        lv_obj_set_style_text_color(meta_lbl, lv_color_black(), 0);
        if (cfg->meta_font != NULL) {
            lv_obj_set_style_text_font(meta_lbl, cfg->meta_font, 0);
        }
    }

    if (!surface->ui_readonly && blk->verbs_mask != 0u && ui->group != NULL &&
        ui->actionable_count < MS_MAX_BLOCKS) {
        lv_obj_add_flag(item, LV_OBJ_FLAG_CLICKABLE);
        lv_group_add_obj(ui->group, item);
        ui->actionable_indices[ui->actionable_count] = idx;
        ui->actionable_objs[ui->actionable_count] = item;
        ui->actionable_count++;
    }
}

#else /* CONFIG_MS_TARGET_LCD */

static void render_metric_chart_lcd(lv_obj_t *card, const ms_block_t *blk,
                                    const ms_display_cfg_t *cfg, ms_lvgl_ui_t *ui)
{
    if (blk->spark_len == 0u) return;
    lv_obj_t *chart = lv_chart_create(card);
    int32_t w = cfg->width > 48u ? (int32_t)(cfg->width - 48u) : 160;
    lv_obj_set_size(chart, w, 90);
    lv_chart_set_type(chart, LV_CHART_TYPE_LINE);
    lv_chart_set_point_count(chart, (uint32_t)blk->spark_len);

    int32_t min_v = blk->spark[0];
    int32_t max_v = blk->spark[0];
    for (uint8_t i = 1u; i < blk->spark_len; i++) {
        if (blk->spark[i] < min_v) min_v = blk->spark[i];
        if (blk->spark[i] > max_v) max_v = blk->spark[i];
    }
    if (min_v == max_v) {
        if (min_v > INT32_MIN) min_v -= 1;
        if (max_v < INT32_MAX) max_v += 1;
    }
    lv_chart_set_axis_range(chart, LV_CHART_AXIS_PRIMARY_Y, min_v, max_v);
    lv_chart_series_t *ser =
        lv_chart_add_series(chart, lv_palette_main(LV_PALETTE_BLUE), LV_CHART_AXIS_PRIMARY_Y);
    for (uint8_t i = 0u; i < blk->spark_len; i++) {
        lv_chart_set_next_value(chart, ser, blk->spark[i]);
    }
    ui->chart_count++;
}

static void render_block_lcd(lv_obj_t *parent, const ms_surface_t *surface, uint8_t idx,
                             const ms_display_cfg_t *cfg, ms_lvgl_ui_t *ui)
{
    const ms_block_t *blk = &surface->blocks[idx];
    lv_obj_t *card = lv_obj_create(parent);
    lv_obj_set_size(card, cfg->width > 24u ? (int32_t)(cfg->width - 24u) : (int32_t)cfg->width,
                    blk->kind == MS_BLOCK_METRIC && blk->spark_len > 0u ? 148 : 56);
    lv_obj_set_flex_flow(card, LV_FLEX_FLOW_COLUMN);
    lv_obj_set_style_pad_all(card, 6, 0);

    lv_obj_t *lbl = lv_label_create(card);
    if (cfg->body_font != NULL) {
        lv_obj_set_style_text_font(lbl, cfg->body_font, 0);
    }
    if (blk->kind == MS_BLOCK_ROW) {
        lv_label_set_text_fmt(lbl, "%s %s", blk->checked ? "[x]" : "[ ]", blk->label);
    } else {
        lv_label_set_text_fmt(lbl, "%s: %s", blk->label, blk->value);
    }
    if (blk->meta[0] != '\0') {
        lv_obj_t *meta_lbl = lv_label_create(card);
        lv_label_set_text(meta_lbl, blk->meta);
        if (cfg->meta_font != NULL) {
            lv_obj_set_style_text_font(meta_lbl, cfg->meta_font, 0);
        }
    }
    if (blk->kind == MS_BLOCK_METRIC) {
        render_metric_chart_lcd(card, blk, cfg, ui);
    }
}

#endif /* CONFIG_MS_TARGET_LCD */

bool ms_lvgl_render_surface(lv_obj_t *parent,
                            const ms_surface_t *surface,
                            bool stale,
                            const ms_display_cfg_t *cfg,
                            ms_lvgl_ui_t *out_ui)
{
    if (parent == NULL || surface == NULL || out_ui == NULL) return false;
    memset(out_ui, 0, sizeof(*out_ui));

    ms_display_cfg_t local_cfg = {
        .width = 800u,
        .height = 480u,
        .title_font = NULL,
        .body_font = ms_lvgl_default_body_font(),
        .meta_font = NULL,
    };
    if (cfg != NULL) {
        if (cfg->width > 0u) local_cfg.width = cfg->width;
        if (cfg->height > 0u) local_cfg.height = cfg->height;
        local_cfg.title_font = cfg->title_font;
        if (cfg->body_font != NULL) local_cfg.body_font = cfg->body_font;
        local_cfg.meta_font = cfg->meta_font;
    }

    lv_obj_t *root = lv_obj_create(parent);
    lv_obj_set_size(root, (int32_t)local_cfg.width, (int32_t)local_cfg.height);
    lv_obj_set_flex_flow(root, LV_FLEX_FLOW_COLUMN);
    lv_obj_set_style_pad_all(root, 8, 0);
#ifndef CONFIG_MS_TARGET_LCD
    lv_obj_set_style_bg_color(root, lv_color_white(), 0);
    lv_obj_set_style_bg_opa(root, LV_OPA_COVER, 0);
    out_ui->group = lv_group_create();
#endif
    out_ui->root = root;

    format_header(root, surface, stale, &local_cfg, out_ui);

    size_t count = surface->block_count <= MS_MAX_BLOCKS ? surface->block_count : MS_MAX_BLOCKS;
    for (size_t i = 0u; i < count; i++) {
#ifndef CONFIG_MS_TARGET_LCD
        render_block_eink(root, surface, (uint8_t)i, &local_cfg, out_ui);
#else
        render_block_lcd(root, surface, (uint8_t)i, &local_cfg, out_ui);
#endif
    }
    return true;
}

void ms_lvgl_ui_destroy(ms_lvgl_ui_t *ui)
{
    if (ui == NULL) return;
#ifndef CONFIG_MS_TARGET_LCD
    if (ui->group != NULL) {
        lv_group_delete(ui->group);
        ui->group = NULL;
    }
#endif
    memset(ui, 0, sizeof(*ui));
}

#ifndef CONFIG_MS_TARGET_LCD

bool ms_lvgl_bind_rotary_indev(ms_lvgl_ui_t *ui, lv_indev_t *indev)
{
    if (ui == NULL || ui->group == NULL || indev == NULL) return false;
    lv_indev_set_group(indev, ui->group);
    return true;
}

void ms_lvgl_rotary_step(ms_lvgl_ui_t *ui, int32_t delta)
{
    if (ui == NULL || ui->group == NULL || ui->actionable_count == 0u) return;
    int32_t steps = delta % (int32_t)ui->actionable_count;
    if (steps > 0) {
        for (int32_t i = 0; i < steps; i++) {
            lv_group_focus_next(ui->group);
        }
    } else if (steps < 0) {
        for (int32_t i = 0; i > steps; i--) {
            lv_group_focus_prev(ui->group);
        }
    }
}

static uint8_t select_primary_verb(const ms_block_t *blk)
{
    if ((blk->verbs_mask & MS_VERB_DONE) != 0u) return MS_VERB_DONE;
    if ((blk->verbs_mask & MS_VERB_ACK) != 0u) return MS_VERB_ACK;
    if ((blk->verbs_mask & MS_VERB_SNOOZE) != 0u) return MS_VERB_SNOOZE;
    if ((blk->verbs_mask & MS_VERB_REFRESH) != 0u) return MS_VERB_REFRESH;
    if ((blk->verbs_mask & MS_VERB_VIEW) != 0u) return MS_VERB_VIEW;
    return 0u;
}

bool ms_lvgl_rotary_activate(const ms_lvgl_ui_t *ui,
                             const ms_surface_t *surface,
                             const char *idem_key,
                             ms_action_req_t *out_req)
{
    if (ui == NULL || surface == NULL || idem_key == NULL || out_req == NULL) return false;
    if (surface->ui_readonly || ui->group == NULL || ui->actionable_count == 0u) return false;

    lv_obj_t *focused = lv_group_get_focused(ui->group);
    if (focused == NULL) return false;

    uint8_t blk_idx = MS_MAX_BLOCKS;
    for (uint8_t i = 0u; i < ui->actionable_count; i++) {
        if (ui->actionable_objs[i] == focused) {
            blk_idx = ui->actionable_indices[i];
            break;
        }
    }
    if (blk_idx >= surface->block_count) return false;

    const ms_block_t *blk = &surface->blocks[blk_idx];
    uint8_t verb = select_primary_verb(blk);
    if (verb == 0u) return false;

    size_t idem_len = strlen(idem_key);
    if (idem_len == 0u || idem_len >= sizeof(out_req->idem_key)) return false;

    memset(out_req, 0, sizeof(*out_req));
    memcpy(out_req->idem_key, idem_key, idem_len + 1u);
    out_req->gen = surface->gen;
    out_req->verb = verb;
    snprintf(out_req->target, sizeof(out_req->target), "%s", blk->id);
    if (verb == MS_VERB_DONE) {
        out_req->has_param_bool = true;
        out_req->param_bool = !blk->checked;
        out_req->param_key = "done";
    }
    return true;
}

#endif /* !CONFIG_MS_TARGET_LCD */

#else
typedef int ff_ms_lvgl_disabled_tu_t;
#endif /* CONFIG_MS_ENABLE_LVGL || FF_MS_HOST_LVGL_STUB */
