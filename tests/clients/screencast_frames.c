/* A real PipeWire sink for verifying negotiated video and frame contents. */
#include <inttypes.h>
#include <pipewire/pipewire.h>
#include <spa/param/video/format-utils.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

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

static void visible_node(void *data, uint32_t id, uint32_t permissions, const char *type,
                         uint32_t version, const struct spa_dict *props)
{
    if (strcmp(type, PW_TYPE_INTERFACE_Node) == 0) {
        const char *name = props ? spa_dict_lookup(props, PW_KEY_NODE_NAME) : NULL;
        printf("visible %u %s\n", id, name ? name : "");
        fflush(stdout);
    }
}

static const struct pw_registry_events registry_events = {
    PW_VERSION_REGISTRY_EVENTS,
    .global = visible_node,
};

int main(int argc, char **argv)
{
    if (argc != 1 && argc != 3 && argc != 5)
        return 2;
    bool remote = argc == 5;
    int width = argc > 1 ? atoi(argv[1]) : 64;
    int height = argc > 1 ? atoi(argv[2]) : 32;
    int fd = remote ? atoi(argv[3]) : -1;
    uint32_t target = remote ? (uint32_t)strtoul(argv[4], NULL, 10) : PW_ID_ANY;
    if (width <= 0 || width > 3200 || height <= 0 || height > 2400)
        return 2;
    pw_init(NULL, NULL);
    struct probe probe = { .loop = pw_main_loop_new(NULL) };
    if (probe.loop == NULL)
        return 1;
    struct pw_loop *loop = pw_main_loop_get_loop(probe.loop);
    struct pw_context *context = NULL;
    struct pw_core *core = NULL;
    struct pw_registry *registry = NULL;
    struct spa_hook registry_listener, stream_listener;
    if (remote) {
        context = pw_context_new(loop, NULL, 0);
        if (context != NULL)
            core = pw_context_connect_fd(context, fd, NULL, 0);
        if (core != NULL)
            registry = pw_core_get_registry(core, PW_VERSION_REGISTRY, 0);
        if (registry == NULL) {
            probe.result = 1;
            goto out;
        }
        pw_registry_add_listener(registry, &registry_listener, &registry_events, &probe);
    }
    struct pw_properties *props = pw_properties_new(
        PW_KEY_MEDIA_TYPE, "Video", PW_KEY_MEDIA_CATEGORY, "Capture",
        PW_KEY_NODE_NAME, "luma-frame-probe", NULL);
    if (remote) {
        probe.stream = pw_stream_new(core, "luma-frame-probe", props);
        if (probe.stream != NULL)
            pw_stream_add_listener(probe.stream, &stream_listener, &events, &probe);
    } else {
        probe.stream = pw_stream_new_simple(loop, "luma-frame-probe", props, &events, &probe);
    }
    uint8_t storage[256];
    struct spa_pod_builder builder = SPA_POD_BUILDER_INIT(storage, sizeof(storage));
    const struct spa_pod *format = spa_format_video_raw_build(&builder, SPA_PARAM_EnumFormat,
        &SPA_VIDEO_INFO_RAW_INIT(.format = SPA_VIDEO_FORMAT_RGBA, .size = SPA_RECTANGLE(width, height)));
    enum pw_stream_flags flags = PW_STREAM_FLAG_MAP_BUFFERS;
    if (remote)
        flags |= PW_STREAM_FLAG_AUTOCONNECT;
    if (probe.stream == NULL || pw_stream_connect(probe.stream, PW_DIRECTION_INPUT, target, flags, &format, 1) < 0) {
        probe.result = 1;
    } else if (pw_main_loop_run(probe.loop) < 0) {
        probe.result = 1;
    }
    if (probe.stream != NULL)
        pw_stream_destroy(probe.stream);
out:
    if (registry != NULL) {
        spa_hook_remove(&registry_listener);
        pw_proxy_destroy((struct pw_proxy *)registry);
    }
    if (core != NULL)
        pw_core_disconnect(core);
    if (context != NULL)
        pw_context_destroy(context);
    pw_main_loop_destroy(probe.loop);
    pw_deinit();
    return probe.result;
}
