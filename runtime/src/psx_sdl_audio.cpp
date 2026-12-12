#include "psx_sdl_audio.h"

#include <algorithm>
#include <atomic>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <vector>

#if defined(PSX_SDL3)

static SDL_AudioStream *s_audio_stream;
static PsxSdlAudioCallback s_audio_callback;
static void *s_audio_userdata;

/* Optional master-output capture (PSX_AUDIO_CAPTURE=<path.wav>), for
 * recording SPU-sequenced FMV music that has no disc stream to extract.
 * The WAV header is repatched after every chunk so the file stays valid
 * even if the process is killed mid-recording. Push-side tap: the feed
 * callback below runs on SDL's audio thread. */
static FILE *s_cap_f = nullptr;
static int s_cap_tried = 0;
static int s_cap_freq = 0;
static Uint8 s_cap_channels = 0;
static SDL_AudioFormat s_cap_format = SDL_AUDIO_S16LE;
static std::atomic<Uint64> s_cap_frames{0};

static void cap_write_header(void)
{
    if (!s_cap_f) return;
    const Uint32 data_bytes = (Uint32)(s_cap_frames.load(std::memory_order_relaxed) *
                                       s_cap_channels * 2u);
    unsigned char h[44] = {0};
    std::memcpy(h, "RIFF", 4);
    uint32_t riff_size = 36 + data_bytes;
    std::memcpy(h + 4, &riff_size, 4);
    std::memcpy(h + 8, "WAVEfmt ", 8);
    uint32_t fmt_size = 16;
    std::memcpy(h + 16, &fmt_size, 4);
    uint16_t fmt_tag = 1, chans = s_cap_channels;
    std::memcpy(h + 20, &fmt_tag, 2);
    std::memcpy(h + 22, &chans, 2);
    uint32_t rate = (uint32_t)s_cap_freq;
    std::memcpy(h + 24, &rate, 4);
    uint32_t byte_rate = rate * chans * 2u;
    std::memcpy(h + 28, &byte_rate, 4);
    uint16_t block_align = chans * 2u, bits = 16;
    std::memcpy(h + 32, &block_align, 2);
    std::memcpy(h + 34, &bits, 2);
    std::memcpy(h + 36, "data", 4);
    std::memcpy(h + 40, &data_bytes, 4);
    long cur = std::ftell(s_cap_f);
    std::fseek(s_cap_f, 0, SEEK_SET);
    std::fwrite(h, 1, 44, s_cap_f);
    std::fseek(s_cap_f, cur, SEEK_SET);
}

static void cap_maybe_open(const PsxSdlAudioSpec *want)
{
    if (s_cap_tried) return;
    s_cap_tried = 1;
    const char *path = std::getenv("PSX_AUDIO_CAPTURE");
    if (!path || !path[0]) return;
    if (want->format != SDL_AUDIO_S16LE && want->format != SDL_AUDIO_F32LE) {
        std::fprintf(stderr, "psxrecomp: PSX_AUDIO_CAPTURE: unsupported audio format %u, capture off\n",
                     (unsigned)want->format);
        return;
    }
    s_cap_freq = want->freq;
    s_cap_channels = want->channels;
    s_cap_format = want->format;
    s_cap_f = std::fopen(path, "wb");
    if (!s_cap_f) {
        std::fprintf(stderr, "psxrecomp: PSX_AUDIO_CAPTURE: cannot open %s\n", path);
        return;
    }
    unsigned char zero[44] = {0};
    std::fwrite(zero, 1, 44, s_cap_f);
    cap_write_header();
    std::fprintf(stdout, "psxrecomp: audio capture -> %s (%d Hz, %d ch)\n",
                 path, s_cap_freq, (int)s_cap_channels);
    std::fflush(stdout);
}

static void cap_write(const Uint8 *buf, int bytes)
{
    if (!s_cap_f) return;
    if (s_cap_format == SDL_AUDIO_F32LE) {
        const int frames = bytes / (4 * (int)s_cap_channels);
        std::vector<unsigned char> tmp;
        tmp.reserve((size_t)frames * s_cap_channels * 2);
        const float *in = (const float *)buf;
        for (int i = 0; i < frames * (int)s_cap_channels; i++) {
            float v = in[i];
            if (v > 1.f) v = 1.f;
            if (v < -1.f) v = -1.f;
            int16_t s = (int16_t)(v * 32767.f);
            tmp.push_back((unsigned char)(s & 0xFF));
            tmp.push_back((unsigned char)((s >> 8) & 0xFF));
        }
        std::fwrite(tmp.data(), 1, tmp.size(), s_cap_f);
        s_cap_frames.fetch_add((Uint64)frames, std::memory_order_relaxed);
    } else {
        std::fwrite(buf, 1, (size_t)bytes, s_cap_f);
        s_cap_frames.fetch_add((Uint64)(bytes / (2 * (int)s_cap_channels)),
                               std::memory_order_relaxed);
    }
    std::fflush(s_cap_f);
    cap_write_header();
}

static void SDLCALL psx_sdl3_audio_feed(
    void *, SDL_AudioStream *stream, int additional_amount, int)
{
    Uint8 buffer[16384];
    while (s_audio_callback && additional_amount > 0) {
        const int chunk = std::min(additional_amount, (int)sizeof(buffer));
        s_audio_callback(s_audio_userdata, buffer, chunk);
        cap_write(buffer, chunk);
        if (!SDL_PutAudioStreamData(stream, buffer, chunk)) break;
        additional_amount -= chunk;
    }
}

extern "C" SDL_AudioDeviceID psx_sdl_audio_open(
    const PsxSdlAudioSpec *want, PsxSdlAudioSpec *have)
{
    if (!want || s_audio_stream) return 0;

    SDL_AudioSpec requested;
    SDL_zero(requested);
    requested.freq = want->freq;
    requested.format = want->format;
    requested.channels = want->channels;

    s_audio_callback = want->callback;
    s_audio_userdata = want->userdata;
    s_audio_stream = SDL_OpenAudioDeviceStream(
        SDL_AUDIO_DEVICE_DEFAULT_PLAYBACK,
        &requested,
        s_audio_callback ? psx_sdl3_audio_feed : nullptr,
        nullptr);
    if (!s_audio_stream) {
        s_audio_callback = nullptr;
        s_audio_userdata = nullptr;
        return 0;
    }

    cap_maybe_open(want);

    const SDL_AudioDeviceID device = SDL_GetAudioStreamDevice(s_audio_stream);
    if (have) {
        /* Report the stream input spec. SDL3 converts from this format to the
         * device format internally; reporting the device format here makes the
         * runtime generate at the wrong rate before SDL resamples it again. */
        std::memset(have, 0, sizeof(*have));
        have->freq = requested.freq;
        have->format = requested.format;
        have->channels = requested.channels;
        have->samples = want->samples;
    }

    return device;
}

extern "C" int psx_sdl_audio_resume(SDL_AudioDeviceID)
{
    return s_audio_stream && SDL_ResumeAudioStreamDevice(s_audio_stream)
               ? 0
               : -1;
}

extern "C" void psx_sdl_audio_close(SDL_AudioDeviceID)
{
    if (s_audio_stream) SDL_DestroyAudioStream(s_audio_stream);
    s_audio_stream = nullptr;
    s_audio_callback = nullptr;
    s_audio_userdata = nullptr;
    if (s_cap_f) {
        cap_write_header();
        std::fprintf(stdout, "psxrecomp: audio capture done (%llu frames)\n",
                     (unsigned long long)s_cap_frames.load(std::memory_order_relaxed));
        std::fclose(s_cap_f);
        s_cap_f = nullptr;
    }
}

extern "C" Uint64 psx_sdl_audio_capture_frames(void)
{
    return s_cap_frames.load(std::memory_order_relaxed);
}

extern "C" void psx_sdl_audio_clear(SDL_AudioDeviceID)
{
    if (s_audio_stream) (void)SDL_ClearAudioStream(s_audio_stream);
}

extern "C" Uint32 psx_sdl_audio_queued_size(SDL_AudioDeviceID)
{
    if (!s_audio_stream) return 0;
    const int queued = SDL_GetAudioStreamQueued(s_audio_stream);
    return queued > 0 ? (Uint32)queued : 0;
}

extern "C" int psx_sdl_audio_queue(
    SDL_AudioDeviceID, const void *data, Uint32 bytes)
{
    return s_audio_stream &&
           SDL_PutAudioStreamData(s_audio_stream, data, (int)bytes)
               ? 0
               : -1;
}

extern "C" void psx_sdl_audio_lock(SDL_AudioDeviceID)
{
    if (s_audio_stream) (void)SDL_LockAudioStream(s_audio_stream);
}

extern "C" void psx_sdl_audio_unlock(SDL_AudioDeviceID)
{
    if (s_audio_stream) (void)SDL_UnlockAudioStream(s_audio_stream);
}

#else

extern "C" SDL_AudioDeviceID psx_sdl_audio_open(
    const PsxSdlAudioSpec *want, PsxSdlAudioSpec *have)
{
    SDL_AudioSpec requested;
    SDL_AudioSpec obtained;
    SDL_zero(requested);
    SDL_zero(obtained);
    requested.freq = want->freq;
    requested.format = want->format;
    requested.channels = want->channels;
    requested.samples = want->samples;
    requested.callback = want->callback;
    requested.userdata = want->userdata;
    const SDL_AudioDeviceID device = SDL_OpenAudioDevice(
        nullptr, 0, &requested, &obtained,
        want->allow_frequency_change ? SDL_AUDIO_ALLOW_FREQUENCY_CHANGE : 0);
    if (device && have) {
        std::memset(have, 0, sizeof(*have));
        have->freq = obtained.freq;
        have->format = obtained.format;
        have->channels = obtained.channels;
        have->samples = obtained.samples;
    }
    return device;
}

extern "C" int psx_sdl_audio_resume(SDL_AudioDeviceID device)
{
    SDL_PauseAudioDevice(device, 0);
    return 0;
}

extern "C" void psx_sdl_audio_close(SDL_AudioDeviceID device)
{
    SDL_CloseAudioDevice(device);
}

extern "C" void psx_sdl_audio_clear(SDL_AudioDeviceID device)
{
    SDL_ClearQueuedAudio(device);
}

extern "C" Uint32 psx_sdl_audio_queued_size(SDL_AudioDeviceID device)
{
    return SDL_GetQueuedAudioSize(device);
}

extern "C" int psx_sdl_audio_queue(
    SDL_AudioDeviceID device, const void *data, Uint32 bytes)
{
    return SDL_QueueAudio(device, data, bytes);
}

extern "C" Uint64 psx_sdl_audio_capture_frames(void) { return 0; }

extern "C" void psx_sdl_audio_lock(SDL_AudioDeviceID device)
{
    SDL_LockAudioDevice(device);
}

extern "C" void psx_sdl_audio_unlock(SDL_AudioDeviceID device)
{
    SDL_UnlockAudioDevice(device);
}

#endif
