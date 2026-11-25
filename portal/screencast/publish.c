/* Own a PipeWire video node fed with immutable compositor RGBA frames. */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <pipewire/pipewire.h>
#include <spa/param/video/format-utils.h>
#include <spa/utils/result.h>
#include <spa/utils/string.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <unistd.h>

#define MAX_CONSUMERS 8

struct consumer {
    uint32_t port, node;
    struct pw_proxy *link;
};

struct publisher {
    struct pw_main_loop *loop;
    struct pw_stream *stream;
    const void *frame;
    unsigned width, height;
    size_t size;
    bool ready, stopping, portal;
    struct pw_registry *registry;
    struct spa_hook registry_listener;
    uint32_t output;
    struct consumer consumers[MAX_CONSUMERS];
    int result;
};

static void connect_consumers(struct publisher *publisher)
{
    if (publisher->output == PW_ID_ANY)
        return;
    struct pw_core *core = pw_stream_get_core(publisher->stream);
    uint32_t source = pw_stream_get_node_id(publisher->stream);
    for (size_t i = 0; i < MAX_CONSUMERS; ++i) {
        struct consumer *consumer = &publisher->consumers[i];
        if (consumer->port == 0 || consumer->link != NULL)
            continue;
        struct pw_properties *props = pw_properties_new(NULL, NULL);
        if (props == NULL)
            continue;
        pw_properties_setf(props, PW_KEY_LINK_OUTPUT_NODE, "%u", source);
        pw_properties_setf(props, PW_KEY_LINK_OUTPUT_PORT, "%u", publisher->output);
        pw_properties_setf(props, PW_KEY_LINK_INPUT_NODE, "%u", consumer->node);
        pw_properties_setf(props, PW_KEY_LINK_INPUT_PORT, "%u", consumer->port);
        consumer->link = pw_core_create_object(core, "link-factory", PW_TYPE_INTERFACE_Link,
                                               PW_VERSION_LINK, &props->dict, 0);
        pw_properties_free(props);
    }
}

static void add_port(void *data, uint32_t id, uint32_t permissions, const char *type,
                     uint32_t version, const struct spa_dict *props)
{
    struct publisher *publisher = data;
    const char *direction, *owner;
    uint32_t node;
    if (!spa_streq(type, PW_TYPE_INTERFACE_Port) || props == NULL
        || (direction = spa_dict_lookup(props, PW_KEY_PORT_DIRECTION)) == NULL
        || (owner = spa_dict_lookup(props, PW_KEY_NODE_ID)) == NULL || !spa_atou32(owner, &node, 10))
        return;
    if (spa_streq(direction, "out") && node == pw_stream_get_node_id(publisher->stream)) {
        publisher->output = id;
    } else if (spa_streq(direction, "in")) {
        /* The portal graph is recreated for each share and contains one source.
         * Only clients holding that share's granted media descriptor can add sinks. */
        for (size_t i = 0; i < MAX_CONSUMERS; ++i) {
            struct consumer *consumer = &publisher->consumers[i];
            if (consumer->port == 0) {
                *consumer = (struct consumer) { .port = id, .node = node };
                break;
            }
        }
    }
    connect_consumers(publisher);
}

static void remove_port(void *data, uint32_t id)
{
    struct publisher *publisher = data;
    bool output = publisher->output == id;
    if (output)
        publisher->output = PW_ID_ANY;
    for (size_t i = 0; i < MAX_CONSUMERS; ++i) {
        struct consumer *consumer = &publisher->consumers[i];
        if (consumer->link && (output || consumer->port == id)) {
            pw_proxy_destroy(consumer->link);
            consumer->link = NULL;
        }
        if (consumer->port == id)
            consumer->port = 0;
    }
}

static const struct pw_registry_events graph_events = {
    PW_VERSION_REGISTRY_EVENTS,
    .global = add_port,
    .global_remove = remove_port,
};

static void discard_frame(struct publisher *publisher)
{
    if (publisher->frame != NULL)
        munmap((void *)publisher->frame, publisher->size);
    publisher->frame = NULL;
}

static void receive_frame(void *data, int fd, uint32_t mask)
{
    struct publisher *publisher = data;
    char tag;
    struct iovec payload = { .iov_base = &tag, .iov_len = sizeof(tag) };
    union {
        struct cmsghdr alignment;
        char bytes[CMSG_SPACE(sizeof(int))];
    } ancillary;
    struct msghdr packet = {
        .msg_iov = &payload, .msg_iovlen = 1,
        .msg_control = ancillary.bytes, .msg_controllen = sizeof(ancillary.bytes),
    };
    ssize_t received = recvmsg(fd, &packet, MSG_DONTWAIT | MSG_CMSG_CLOEXEC);
    if (received < 0 && (errno == EAGAIN || errno == EINTR) && !(mask & (SPA_IO_HUP | SPA_IO_ERR)))
        return;
    if (received <= 0) {
        publisher->result = received < 0 && errno != ECONNRESET && !(mask & SPA_IO_HUP);
        pw_main_loop_quit(publisher->loop);
        return;
    }

    int frame_fd = -1;
    unsigned fd_count = 0;
    for (struct cmsghdr *msg = CMSG_FIRSTHDR(&packet); msg; msg = CMSG_NXTHDR(&packet, msg)) {
        if (msg->cmsg_level != SOL_SOCKET || msg->cmsg_type != SCM_RIGHTS)
            continue;
        size_t count = (msg->cmsg_len - CMSG_LEN(0)) / sizeof(int);
        for (size_t index = 0; index < count; ++index) {
            int descriptor;
            memcpy(&descriptor, CMSG_DATA(msg) + index * sizeof(int), sizeof(descriptor));
            if (++fd_count == 1)
                frame_fd = descriptor;
            else
                close(descriptor);
        }
    }
    const int required = F_SEAL_WRITE | F_SEAL_GROW | F_SEAL_SHRINK;
    struct stat metadata;
    int seals = frame_fd < 0 ? -1 : fcntl(frame_fd, F_GET_SEALS);
    const void *frame = MAP_FAILED;
    if (!(packet.msg_flags & (MSG_TRUNC | MSG_CTRUNC)) && received == 1 && tag == 'F' && fd_count == 1
        && seals >= 0 && (seals & required) == required && fstat(frame_fd, &metadata) == 0
        && S_ISREG(metadata.st_mode) && metadata.st_size == (off_t)publisher->size)
        /* The inherited descriptor can still be O_RDWR even after sealing. */
        frame = mmap(NULL, publisher->size, PROT_READ, MAP_PRIVATE, frame_fd, 0);
    if (frame_fd >= 0)
        close(frame_fd);
    if (frame == MAP_FAILED)
        return;
    discard_frame(publisher);
    publisher->frame = frame;
    if (pw_stream_get_state(publisher->stream, NULL) == PW_STREAM_STATE_STREAMING)
        pw_stream_trigger_process(publisher->stream);
    if (send(fd, "A", 1, MSG_DONTWAIT | MSG_NOSIGNAL) != 1) {
        publisher->result = errno != EPIPE && errno != ECONNRESET;
        pw_main_loop_quit(publisher->loop);
    }
}

static void state_changed(void *data, enum pw_stream_state previous,
                          enum pw_stream_state state, const char *error)
{
    struct publisher *publisher = data;
    if (publisher->stopping)
        return;
    if (state == PW_STREAM_STATE_ERROR || (state == PW_STREAM_STATE_UNCONNECTED && previous != state)) {
        fprintf(stderr, "%s\n", error ? error : "PipeWire connection closed");
        publisher->result = 1;
        pw_main_loop_quit(publisher->loop);
    } else if (state == PW_STREAM_STATE_PAUSED && !publisher->ready) {
        if (publisher->portal) {
            struct pw_core *core = pw_stream_get_core(publisher->stream);
            publisher->registry = pw_core_get_registry(core, PW_VERSION_REGISTRY, 0);
            if (publisher->registry == NULL) {
                publisher->result = 1;
                pw_main_loop_quit(publisher->loop);
                return;
            }
            pw_registry_add_listener(publisher->registry, &publisher->registry_listener, &graph_events, publisher);
        }
        publisher->ready = true;
        printf("%u\n", pw_stream_get_node_id(publisher->stream));
        fflush(stdout);
    } else if (state == PW_STREAM_STATE_STREAMING && publisher->frame != NULL) {
        pw_stream_trigger_process(publisher->stream);
    }
}

static void parameters_changed(void *data, uint32_t id, const struct spa_pod *format)
{
    struct publisher *publisher = data;
    if (id != SPA_PARAM_Format || format == NULL)
        return;
    struct spa_video_info_raw info;
    if (spa_format_video_raw_parse(format, &info) < 0 || info.format != SPA_VIDEO_FORMAT_RGBA
        || info.size.width != publisher->width || info.size.height != publisher->height) {
        pw_stream_set_error(publisher->stream, -EINVAL, "Unexpected frame format");
        return;
    }
    uint8_t storage[256];
    struct spa_pod_builder builder = SPA_POD_BUILDER_INIT(storage, sizeof(storage));
    const struct spa_pod *buffers = spa_pod_builder_add_object(&builder,
        SPA_TYPE_OBJECT_ParamBuffers, SPA_PARAM_Buffers,
        SPA_PARAM_BUFFERS_buffers, SPA_POD_CHOICE_RANGE_Int(4, 2, 8),
        SPA_PARAM_BUFFERS_blocks, SPA_POD_Int(1),
        SPA_PARAM_BUFFERS_size, SPA_POD_Int((int)publisher->size),
        SPA_PARAM_BUFFERS_stride, SPA_POD_Int((int)publisher->width * 4),
        SPA_PARAM_BUFFERS_dataType, SPA_POD_CHOICE_FLAGS_Int(1 << SPA_DATA_MemFd));
    pw_stream_update_params(publisher->stream, &buffers, 1);
}

static void allocate_buffer(void *data, struct pw_buffer *buffer)
{
    struct publisher *publisher = data;
    struct spa_buffer *spa = buffer->buffer;
    if (spa->n_datas != 1 || !(spa->datas[0].type & (1 << SPA_DATA_MemFd))) {
        pw_stream_set_error(publisher->stream, -EINVAL, "ScreenCast requires a MemFd plane");
        return;
    }
    /* PipeWire 0.3 allocates MemPtr planes unless the source owns allocation.
     * Only the publisher's existing mapping may write the shared pixels. */
    int fd = memfd_create("luma-pipewire-frame", MFD_CLOEXEC | MFD_ALLOW_SEALING);
    void *pixels = MAP_FAILED;
    if (fd >= 0 && ftruncate(fd, (off_t)publisher->size) == 0)
        pixels = mmap(NULL, publisher->size, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (pixels == MAP_FAILED ||
        fcntl(fd, F_ADD_SEALS, F_SEAL_SHRINK | F_SEAL_GROW | F_SEAL_FUTURE_WRITE | F_SEAL_SEAL) < 0) {
        int error = errno;
        if (pixels != MAP_FAILED)
            munmap(pixels, publisher->size);
        if (fd >= 0)
            close(fd);
        pw_stream_set_error(publisher->stream, -error, "Could not allocate a ScreenCast frame");
        return;
    }
    struct spa_data *plane = &spa->datas[0];
    plane->type = SPA_DATA_MemFd;
    plane->flags = SPA_DATA_FLAG_READABLE;
    plane->fd = fd;
    plane->mapoffset = 0;
    plane->maxsize = publisher->size;
    plane->data = pixels;
}

static void release_buffer(void *data, struct pw_buffer *buffer)
{
    struct publisher *publisher = data;
    struct spa_buffer *spa = buffer->buffer;
    if (spa->n_datas == 1 && spa->datas[0].type == SPA_DATA_MemFd && spa->datas[0].data != NULL) {
        munmap(spa->datas[0].data, publisher->size);
        close(spa->datas[0].fd);
    }
}

static void publish_frame(void *data)
{
    struct publisher *publisher = data;
    struct pw_buffer *buffer = pw_stream_dequeue_buffer(publisher->stream);
    if (buffer == NULL)
        return;
    if (buffer->buffer->n_datas == 0 || buffer->buffer->datas[0].chunk == NULL) {
        pw_stream_queue_buffer(publisher->stream, buffer);
        return;
    }
    struct spa_data *plane = &buffer->buffer->datas[0];
    plane->chunk->offset = 0;
    plane->chunk->size = 0;
    plane->chunk->stride = (int)publisher->width * 4;
    plane->chunk->flags = 0;
    if (publisher->frame != NULL && plane->data != NULL && plane->maxsize >= publisher->size) {
        memcpy(plane->data, publisher->frame, publisher->size);
        plane->chunk->size = publisher->size;
        discard_frame(publisher);
    }
    pw_stream_queue_buffer(publisher->stream, buffer);
}

static const struct pw_stream_events stream_events = {
    PW_VERSION_STREAM_EVENTS,
    .state_changed = state_changed,
    .param_changed = parameters_changed,
    .add_buffer = allocate_buffer,
    .remove_buffer = release_buffer,
    .process = publish_frame,
};

static int number(const char *input)
{
    char *end;
    long value = strtol(input, &end, 10);
    return end == input || *end || value <= 0 || value > INT_MAX ? -1 : (int)value;
}

int main(int argc, char **argv)
{
    if (argc != 4 && !(argc == 5 && spa_streq(argv[4], "--portal")))
        return 2;
    int fd = number(argv[1]), width = number(argv[2]), height = number(argv[3]);
    int kind;
    socklen_t kind_size = sizeof(kind);
    if (fd < 3 || width <= 0 || width > 3200 || height <= 0 || height > 2400
        || getsockopt(fd, SOL_SOCKET, SO_TYPE, &kind, &kind_size) != 0 || kind != SOCK_SEQPACKET
        || fcntl(fd, F_SETFD, FD_CLOEXEC) < 0)
        return 2;
    struct publisher publisher = { .width = width, .height = height, .size = (size_t)width * height * 4,
                                   .portal = argc == 5, .output = PW_ID_ANY };
    pw_init(NULL, NULL);
    publisher.loop = pw_main_loop_new(NULL);
    if (publisher.loop == NULL)
        return 1;
    struct pw_loop *loop = pw_main_loop_get_loop(publisher.loop);
    publisher.stream = pw_stream_new_simple(loop, "luma-screencast", pw_properties_new(
        PW_KEY_MEDIA_TYPE, "Video", PW_KEY_MEDIA_CATEGORY, "Capture", PW_KEY_MEDIA_ROLE, "Screen",
        PW_KEY_MEDIA_CLASS, "Video/Source", PW_KEY_NODE_NAME, "luma-screencast", NULL),
        &stream_events, &publisher);
    uint8_t storage[256];
    struct spa_pod_builder builder = SPA_POD_BUILDER_INIT(storage, sizeof(storage));
    struct spa_rectangle size = SPA_RECTANGLE(width, height);
    struct spa_fraction rate = SPA_FRACTION(0, 1), maximum = SPA_FRACTION(30, 1);
    const struct spa_pod *format = spa_pod_builder_add_object(&builder,
        SPA_TYPE_OBJECT_Format, SPA_PARAM_EnumFormat,
        SPA_FORMAT_mediaType, SPA_POD_Id(SPA_MEDIA_TYPE_video),
        SPA_FORMAT_mediaSubtype, SPA_POD_Id(SPA_MEDIA_SUBTYPE_raw),
        SPA_FORMAT_VIDEO_format, SPA_POD_Id(SPA_VIDEO_FORMAT_RGBA),
        SPA_FORMAT_VIDEO_size, SPA_POD_Rectangle(&size),
        SPA_FORMAT_VIDEO_framerate, SPA_POD_Fraction(&rate),
        SPA_FORMAT_VIDEO_maxFramerate, SPA_POD_Fraction(&maximum));
    struct spa_source *input = pw_loop_add_io(loop, fd, SPA_IO_IN | SPA_IO_HUP | SPA_IO_ERR,
                                             false, receive_frame, &publisher);
    int connected = publisher.stream && input ? pw_stream_connect(publisher.stream,
        PW_DIRECTION_OUTPUT, PW_ID_ANY, PW_STREAM_FLAG_DRIVER | PW_STREAM_FLAG_ALLOC_BUFFERS,
        &format, 1) : -ENOMEM;
    if (connected < 0) {
        fprintf(stderr, "Could not create the PipeWire video stream: %s\n", spa_strerror(connected));
        publisher.result = 1;
    } else if (pw_main_loop_run(publisher.loop) < 0) {
        publisher.result = 1;
    }
    publisher.stopping = true;
    if (input != NULL)
        pw_loop_destroy_source(loop, input);
    if (publisher.registry != NULL) {
        spa_hook_remove(&publisher.registry_listener);
        pw_proxy_destroy((struct pw_proxy *)publisher.registry);
        remove_port(&publisher, publisher.output);
    }
    if (publisher.stream != NULL)
        pw_stream_destroy(publisher.stream);
    pw_main_loop_destroy(publisher.loop);
    pw_deinit();
    discard_frame(&publisher);
    return publisher.result;
}
