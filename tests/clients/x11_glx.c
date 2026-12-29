/* Check the modern GLX path needed by X11 clients, including actual rendering. */
#include <GL/glx.h>
#include <GL/glxext.h>
#include <stdio.h>
#include <string.h>

static int has_extension(const char *list, const char *name) {
    const size_t len = strlen(name);
    while (list && *list) {
        list += strspn(list, " ");
        size_t size = strcspn(list, " ");
        if (size == len && memcmp(list, name, len) == 0) return 1;
        list += size;
    }
    return 0;
}

int main(void) {
    Display *display = XOpenDisplay(NULL);
    if (!display) {
        fputs("Could not connect to the session X server\n", stderr);
        return 1;
    }
    int screen = DefaultScreen(display);
    const char *extensions = glXQueryExtensionsString(display, screen);
    if (!has_extension(extensions, "GLX_ARB_create_context")) {
        fputs("Missing GLX_ARB_create_context\n", stderr);
        return 1;
    }
    PFNGLXCREATECONTEXTATTRIBSARBPROC create_context =
        (PFNGLXCREATECONTEXTATTRIBSARBPROC)glXGetProcAddress((const GLubyte *)"glXCreateContextAttribsARB");
    const int attributes[] = {
        GLX_DRAWABLE_TYPE, GLX_PBUFFER_BIT, GLX_RENDER_TYPE, GLX_RGBA_BIT,
        GLX_RED_SIZE, 8, GLX_GREEN_SIZE, 8, GLX_BLUE_SIZE, 8, None
    };
    const int version[] = {
        GLX_CONTEXT_MAJOR_VERSION_ARB, 3, GLX_CONTEXT_MINOR_VERSION_ARB, 3,
        GLX_CONTEXT_PROFILE_MASK_ARB, GLX_CONTEXT_CORE_PROFILE_BIT_ARB, None
    };
    const int size[] = {GLX_PBUFFER_WIDTH, 4, GLX_PBUFFER_HEIGHT, 4, None};
    int count = 0;
    GLXFBConfig *configs = glXChooseFBConfig(display, screen, attributes, &count);
    if (!create_context || !configs || !count) {
        fputs("No GLX 3.3 context constructor or pbuffer configuration\n", stderr);
        return 1;
    }
    GLXContext context = create_context(display, configs[0], NULL, True, version);
    GLXPbuffer surface = glXCreatePbuffer(display, configs[0], size);
    XFree(configs);
    if (!context || !surface || !glXMakeContextCurrent(display, surface, surface, context)) {
        fputs("Could not bind the GLX 3.3 context to the pbuffer\n", stderr);
        return 1;
    }

    GLubyte pixel[4] = {0};
    glClearColor(1, 0, 1, 1);
    glClear(GL_COLOR_BUFFER_BIT);
    glReadPixels(1, 1, 1, 1, GL_RGBA, GL_UNSIGNED_BYTE, pixel);
    printf("GLX %s, pixel %u %u %u\n", glGetString(GL_VERSION), pixel[0], pixel[1], pixel[2]);
    int ok = glGetError() == GL_NO_ERROR && pixel[0] == 255 && pixel[1] == 0 && pixel[2] == 255;
    glXMakeContextCurrent(display, None, None, NULL);
    glXDestroyPbuffer(display, surface);
    glXDestroyContext(display, context);
    XCloseDisplay(display);
    return !ok;
}
