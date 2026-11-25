/* A real PipeWire sink for verifying negotiated video and frame contents. */
#include <inttypes.h>
#include <pipewire/pipewire.h>
#include <spa/param/video/format-utils.h>
#include <stdio.h>
#include <stdlib.h>

struct probe {
    struct pw_main_loop *loop;
    struct pw_stream *stream;
    bool ready;
    int result;
};

static void state_changed(void *data, enum pw_stream_state previous,
                          enum pw_stream_state state, const char *error)
{
    struct probe *probe = data;
    if (state == PW_STREAM_STATE_ERROR || (state == PW_STREAM_STATE_UNCONNECTED && previous != state)) {
        fprintf(stderr, "%s\n", error ? error : "PipeWire connection closed");
        probe->result = 1;
        pw_main_loop_quit(probe->loop);
    } else if (state == PW_STREAM_STATE_PAUSED && !probe->ready) {
        probe->ready = true;
        printf("node %u\n", pw_stream_get_node_id(probe->stream));
        fflush(stdout);
    }
}

static void consume(void *data)
{
    struct probe *probe = data;
    struct pw_buffer *buffer = pw_stream_dequeue_buffer(probe->stream);
    if (buffer == NULL)
        return;
    struct spa_data *plane = &buffer->buffer->datas[0];
    if (plane->data && plane->chunk->offset == 0 && plane->chunk->size > 0
        && plane->chunk->size <= plane->maxsize) {
        const uint8_t *pixels = plane->data;
        uint64_t hash = UINT64_C(14695981039346656037);
        for (uint32_t i = 0; i < plane->chunk->size; ++i)
            hash = (hash ^ pixels[i]) * UINT64_C(1099511628211);
        printf("frame %u %d %016" PRIx64 "\n", plane->chunk->size, plane->chunk->stride, hash);
        fflush(stdout);
    }
    pw_stream_queue_buffer(probe->stream, buffer);
}

static const struct pw_stream_events events = {
    PW_VERSION_STREAM_EVENTS,
    .state_changed = state_changed,
    .process = consume,
};

int main(int argc, char **argv)
{
    if (argc != 1 && argc != 3)
        return 2;
    int width = argc == 3 ? atoi(argv[1]) : 64;
    int height = argc == 3 ? atoi(argv[2]) : 32;
    if (width <= 0 || width > 3200 || height <= 0 || height > 2400)
        return 2;
    pw_init(NULL, NULL);
    struct probe probe = { .loop = pw_main_loop_new(NULL) };
    if (probe.loop == NULL)
        return 1;
    probe.stream = pw_stream_new_simple(pw_main_loop_get_loop(probe.loop), "luma-frame-probe", pw_properties_new(
        PW_KEY_MEDIA_TYPE, "Video", PW_KEY_MEDIA_CATEGORY, "Capture",
        PW_KEY_NODE_NAME, "luma-frame-probe", NULL), &events, &probe);
    uint8_t storage[256];
    struct spa_pod_builder builder = SPA_POD_BUILDER_INIT(storage, sizeof(storage));
    const struct spa_pod *format = spa_format_video_raw_build(&builder, SPA_PARAM_EnumFormat,
        &SPA_VIDEO_INFO_RAW_INIT(.format = SPA_VIDEO_FORMAT_RGBA, .size = SPA_RECTANGLE(width, height)));
    if (probe.stream == NULL || pw_stream_connect(probe.stream, PW_DIRECTION_INPUT, PW_ID_ANY,
        PW_STREAM_FLAG_MAP_BUFFERS, &format, 1) < 0) {
        probe.result = 1;
    } else if (pw_main_loop_run(probe.loop) < 0) {
        probe.result = 1;
    }
    if (probe.stream != NULL)
        pw_stream_destroy(probe.stream);
    pw_main_loop_destroy(probe.loop);
    pw_deinit();
    return probe.result;
}
