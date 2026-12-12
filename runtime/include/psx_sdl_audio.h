#pragma once

#include "psx_sdl.h"

#ifdef __cplusplus
extern "C" {
#endif

typedef void (SDLCALL *PsxSdlAudioCallback)(void *userdata, Uint8 *stream, int len);

typedef struct PsxSdlAudioSpec {
    int freq;
    SDL_AudioFormat format;
    Uint8 channels;
    Uint16 samples;
    int allow_frequency_change;
    PsxSdlAudioCallback callback;
    void *userdata;
} PsxSdlAudioSpec;

SDL_AudioDeviceID psx_sdl_audio_open(
    const PsxSdlAudioSpec *want, PsxSdlAudioSpec *have);
int psx_sdl_audio_resume(SDL_AudioDeviceID device);
void psx_sdl_audio_close(SDL_AudioDeviceID device);
void psx_sdl_audio_clear(SDL_AudioDeviceID device);
Uint32 psx_sdl_audio_queued_size(SDL_AudioDeviceID device);
int psx_sdl_audio_queue(
    SDL_AudioDeviceID device, const void *data, Uint32 bytes);
void psx_sdl_audio_lock(SDL_AudioDeviceID device);
void psx_sdl_audio_unlock(SDL_AudioDeviceID device);

/* Env-gated master-output capture (PSX_AUDIO_CAPTURE=<path.wav>): PCM frames
 * pushed to the device since boot. Zero when capture is off. Used to record
 * SPU-sequenced FMV music (which has no disc stream) for the Extras gallery. */
Uint64 psx_sdl_audio_capture_frames(void);

#ifdef __cplusplus
}
#endif
