#define _POSIX_C_SOURCE 200809L
#include "view.h"

#include <cairo.h>
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <time.h>

static void color(cairo_t *cr, uint32_t rgb)
{
    cairo_set_source_rgb(cr, ((rgb >> 16) & 255)/255.0, ((rgb >> 8) & 255)/255.0, (rgb & 255)/255.0);
}

static void rounded(cairo_t *cr, double x, double y, double width, double height, double radius)
{
    const double quarter = 1.5707963267948966;
    cairo_new_sub_path(cr);
    cairo_arc(cr, x+width-radius, y+radius, radius, -quarter, 0);
    cairo_arc(cr, x+width-radius, y+height-radius, radius, 0, quarter);
    cairo_arc(cr, x+radius, y+height-radius, radius, quarter, 2*quarter);
    cairo_arc(cr, x+radius, y+radius, radius, 2*quarter, 3*quarter);
    cairo_close_path(cr);
}

static void label(cairo_t *cr, double center, double baseline, double size,
                  uint32_t rgb, cairo_font_weight_t weight, const char *text)
{
    cairo_select_font_face(cr, "sans-serif", CAIRO_FONT_SLANT_NORMAL, weight);
    cairo_set_font_size(cr, size);
    cairo_text_extents_t extent;
    cairo_text_extents(cr, text, &extent);
    color(cr, rgb);
    cairo_move_to(cr, center - extent.x_bearing - extent.width/2, baseline);
    cairo_show_text(cr, text);
}

static void emblem(cairo_t *cr, double center, double y)
{
    rounded(cr, center-23, y, 46, 46, 14);
    color(cr, 0x243958);
    cairo_fill(cr);
    color(cr, 0xaed8ff);
    cairo_set_line_width(cr, 2);
    cairo_arc(cr, center, y+20, 5.5, 3.141592653589793, 0);
    cairo_stroke(cr);
    rounded(cr, center-8, y+20, 16, 12, 2.5);
    cairo_stroke(cr);
}

static const char *hint(enum view_status status)
{
    switch (status) {
    case VIEW_CHECKING: return "Checking password…";
    case VIEW_DENIED: return "Couldn’t unlock. Try again.";
    case VIEW_UNAVAILABLE: return "Authentication is unavailable.";
    case VIEW_TIMED_OUT: return "Authentication timed out. Try again.";
    case VIEW_READY: return "Press Enter to unlock";
    }
    return "";
}

int draw_lock_view(void *pixels, int width, int height, int scale, const struct lock_view *view)
{
    cairo_surface_t *surface = cairo_image_surface_create_for_data(
        pixels, CAIRO_FORMAT_RGB24, width, height, width*4);
    cairo_t *cr = cairo_create(surface);
    cairo_scale(cr, scale, scale);
    double w = width/(double)scale;
    double h = height/(double)scale;
    cairo_pattern_t *sky = cairo_pattern_create_radial(w*.55, h*.31, 0, w*.55, h*.31, fmax(w, h)*.77);
    cairo_pattern_add_color_stop_rgb(sky, 0, .114, .212, .352);
    cairo_pattern_add_color_stop_rgb(sky, .52, .052, .104, .19);
    cairo_pattern_add_color_stop_rgb(sky, 1, .022, .044, .084);
    cairo_set_source(cr, sky);
    cairo_paint(cr);
    cairo_pattern_destroy(sky);

    double fit = fmin(1, fmin(w/410, h/460));
    cairo_translate(cr, w/2, h/2);
    cairo_scale(cr, fit, fit);

    time_t now = time(NULL);
    struct tm local;
    if (h >= 360 && localtime_r(&now, &local)) {
        char clock[16], date[48];
        if (strftime(clock, sizeof(clock), "%H:%M", &local) &&
            strftime(date, sizeof(date), "%A, %B %e", &local)) {
            label(cr, 0, -144, 16, 0xbdcfe9, CAIRO_FONT_WEIGHT_NORMAL, date);
            label(cr, 0, -72, 66, 0xf2f7ff, CAIRO_FONT_WEIGHT_BOLD, clock);
        }
    }

    rounded(cr, -173, -37, 346, 249, 24);
    color(cr, 0x111e33);
    cairo_fill_preserve(cr);
    color(cr, 0x385071);
    cairo_set_line_width(cr, 1);
    cairo_stroke(cr);
    emblem(cr, 0, -15);
    label(cr, 0, 62, 24, 0xf1f6ff, CAIRO_FONT_WEIGHT_BOLD, "Session locked");
    char account[42];
    snprintf(account, sizeof(account), "%.32s", view->account);
    label(cr, 0, 87, 13, 0xbfcee3, CAIRO_FONT_WEIGHT_NORMAL, account);

    rounded(cr, -139, 109, 278, 42, 10);
    color(cr, 0x0b1527);
    cairo_fill_preserve(cr);
    color(cr, view->status == VIEW_DENIED ? 0xffa694 : 0x82bbf1);
    cairo_set_line_width(cr, 1.5);
    cairo_stroke(cr);
    if (!view->entered) {
        label(cr, 0, 135, 14, 0xb6c9e6, CAIRO_FONT_WEIGHT_NORMAL, "Password");
    } else {
        size_t visible = view->entered < 18 ? view->entered : 18;
        color(cr, 0xe4efff);
        for (size_t i = 0; i < visible; ++i) {
            cairo_new_sub_path(cr);
            cairo_arc(cr, ((double)i-(visible-1)/2.0)*9, 130, 2.3, 0, 6.283185307179586);
        }
        cairo_fill(cr);
    }
    label(cr, 0, 179, 13, view->status == VIEW_DENIED ? 0xffb2a3 : 0xc1d4ee,
          CAIRO_FONT_WEIGHT_NORMAL, hint(view->status));

    cairo_status_t status = cairo_status(cr);
    cairo_destroy(cr);
    cairo_surface_destroy(surface);
    return status == CAIRO_STATUS_SUCCESS ? 0 : -1;
}
