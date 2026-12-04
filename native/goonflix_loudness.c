/* VLC 3 PCM filter for Goonflix video streams. */
#include <vlc_common.h>
#include <vlc_plugin.h>
#include <vlc_filter.h>
#include <vlc_aout.h>
#include <vlc_block.h>
#include <ebur128.h>

#include <fcntl.h>
#include <math.h>
#include <stdlib.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>

struct loudness {
    ebur128_state *meter;
    volatile unsigned char *controls;
    unsigned channels, rate, frames;
    unsigned channel_mask;
    float norm, target, limiter;
};

static void ResetMeter(struct loudness *state)
{
    if (state->meter)
        ebur128_destroy(&state->meter);
    state->meter = ebur128_init(state->channels, state->rate, EBUR128_MODE_S);
    state->frames = 0;
    state->norm = state->target = state->limiter = 1.0f;
    if (!state->meter)
        return;
    const unsigned flags[] = {
        AOUT_CHAN_LEFT, AOUT_CHAN_RIGHT, AOUT_CHAN_MIDDLELEFT, AOUT_CHAN_MIDDLERIGHT,
        AOUT_CHAN_REARLEFT, AOUT_CHAN_REARRIGHT, AOUT_CHAN_REARCENTER,
        AOUT_CHAN_CENTER, AOUT_CHAN_LFE,
    };
    const int channels[] = {
        EBUR128_LEFT, EBUR128_RIGHT, EBUR128_LEFT_SURROUND, EBUR128_RIGHT_SURROUND,
        EBUR128_LEFT_SURROUND, EBUR128_RIGHT_SURROUND, EBUR128_UNUSED,
        EBUR128_CENTER, EBUR128_UNUSED,
    };
    if (state->channel_mask) {
        unsigned index = 0;
        for (unsigned i = 0; i < sizeof(flags) / sizeof(*flags) && index < state->channels; ++i)
            if (state->channel_mask & flags[i])
                ebur128_set_channel(state->meter, index++, channels[i]);
    }
}

static block_t *Process(filter_t *filter, block_t *block)
{
    struct loudness *state = (void *)filter->p_sys;
    if (block->i_flags & BLOCK_FLAG_DISCONTINUITY)
        ResetMeter(state);

    float *samples = (float *)block->p_buffer;
    const unsigned frames = block->i_nb_samples;
    unsigned count = frames * state->channels;
    for (unsigned i = 0; i < count; ++i)
        if (!isfinite(samples[i]))
            samples[i] = 0;
    if (state->meter && ebur128_add_frames_float(state->meter, samples, frames) == EBUR128_SUCCESS) {
        state->frames = __MIN(state->rate * 3, state->frames + frames);
        double level;
        if (state->frames == state->rate * 3 &&
            ebur128_loudness_shortterm(state->meter, &level) == EBUR128_SUCCESS &&
            isfinite(level) && level > -55.0) {
            const double adjustment = fmax(-12.0, fmin(12.0, -16.0 - level));
            state->target = pow(10.0, adjustment / 20.0);
        }
    }

    float user_gain = __MIN(state->controls[0], 200) / 100.0f;
    const float norm_attack = 1.0f / (state->rate * 0.3f);
    const float norm_release = 1.0f / (state->rate * 2.0f);
    const float limiter_release = 1.0f / (state->rate * 0.15f);
    const float ceiling = 0.89f;
    for (unsigned frame = 0; frame < frames; ++frame) {
        const unsigned begin = frame * state->channels;
        state->norm += (state->target - state->norm) *
                       (state->target < state->norm ? norm_attack : norm_release);
        const float gain = user_gain * state->norm;
        float peak = 0;
        for (unsigned channel = 0; channel < state->channels; ++channel)
            peak = fmaxf(peak, fabsf(samples[begin + channel]));
        peak *= gain;
        const float permitted = peak > ceiling ? ceiling / peak : 1.0f;
        state->limiter = fminf(permitted, state->limiter + (1.0f - state->limiter) * limiter_release);
        for (unsigned channel = 0; channel < state->channels; ++channel)
            samples[begin + channel] *= gain * state->limiter;
    }
    state->controls[1] = 1;
    return block;
}

static int Open(vlc_object_t *object)
{
    filter_t *filter = (filter_t *)object;
    audio_format_t *format = &filter->fmt_in.audio;
    if (!format->i_channels || !format->i_rate)
        return VLC_EGENERIC;

    char *name = var_InheritString(filter, "goonflix-gain-file");
    if (!name)
        return VLC_EGENERIC;
    const int fd = open(name, O_RDWR | O_CLOEXEC | O_NOFOLLOW);
    free(name);
    if (fd < 0)
        return VLC_EGENERIC;
    struct stat info;
    void *controls = MAP_FAILED;
    if (fstat(fd, &info) == 0 && S_ISREG(info.st_mode) && info.st_size == 2)
        controls = mmap(NULL, 2, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    close(fd);
    if (controls == MAP_FAILED)
        return VLC_EGENERIC;

    struct loudness *state = calloc(1, sizeof(*state));
    if (!state) {
        munmap(controls, 2);
        return VLC_ENOMEM;
    }
    state->controls = controls;
    state->rate = format->i_rate;
    state->channels = format->i_channels;
    state->channel_mask = format->i_physical_channels;
    ResetMeter(state);
    if (!state->meter) {
        munmap(controls, 2);
        free(state);
        return VLC_ENOMEM;
    }
    format->i_format = VLC_CODEC_FL32;
    filter->fmt_in.i_codec = VLC_CODEC_FL32;
    aout_FormatPrepare(format);
    filter->fmt_out.audio = *format;
    filter->fmt_out.i_codec = VLC_CODEC_FL32;
    filter->p_sys = (void *)state;
    filter->pf_audio_filter = Process;
    return VLC_SUCCESS;
}

static void Close(vlc_object_t *object)
{
    filter_t *filter = (filter_t *)object;
    struct loudness *state = (void *)filter->p_sys;
    if (state->meter)
        ebur128_destroy(&state->meter);
    state->controls[1] = 0;
    munmap((void *)state->controls, 2);
    free(state);
}

vlc_module_begin()
    set_shortname("Goonflix loudness")
    set_description("Goonflix video-stream loudness and gain")
    set_capability("audio filter", 0)
    add_string("goonflix-gain-file", NULL, "Goonflix gain file", "Private runtime gain control file", false)
    set_callbacks(Open, Close)
vlc_module_end()
