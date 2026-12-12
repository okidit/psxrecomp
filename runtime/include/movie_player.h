#ifndef PSX_MOVIE_PLAYER_H
#define PSX_MOVIE_PLAYER_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Android asset substitution (F2): the runtime plays higher-quality movies
 * extracted from the official Android APK at generate time instead of the
 * disc's own MDEC streams. The manifest (android_assets/manifest.txt next
 * to the exe) maps disc movie runs (disc, start_lba..end_lba) to movie
 * files (MJPEG AVI + optional WAV). Substitution is opt-in by presence of
 * the manifest; PSX_ANDROID_ASSETS=0 disables it, =1 forces the attempt.
 * The emulation itself is untouched: the guest keeps its authentic CD/MDEC
 * timeline, only the pixels written by MDEC DMA-out come from the external
 * movie (the same seam HD texture packs replace VRAM textures through). */

typedef struct MovieSubstEntry {
    int      disc;        /* 1-based PS1 disc number */
    uint32_t start_lba;
    uint32_t end_lba;
    int      str_w;       /* STR frame width from the disc stream header */
    int      str_h;       /* STR frame height */
    char     file[128];   /* file name inside android_assets/movies/ */
} MovieSubstEntry;

/* Load <exe_dir>/android_assets/manifest.txt. Returns entry count. */
int movie_subst_init(const char* exe_dir);
const char* movie_subst_exe_dir(void);
int movie_subst_enabled(void);
int movie_subst_entry_count(void);

/* Called by cdrom.c on every sector fetch. Tracks sequential reads into
 * manifest runs (some titles stream FMVs as plain data reads, others load
 * them to RAM first — see movie_player.cpp) and records a pending
 * substitution request at run entry. Returns 1 when recorded. str_w/str_h
 * come from the current sector's STR header (0 when not an STR sector). */
int movie_subst_note_read(int disc_index0, uint32_t lba, int mode_reg, int xa_active,
                          int str_w, int str_h);
int movie_subst_take_pending(MovieSubstEntry* out);

/* Substitution session (F2 v2): the guest keeps its authentic timeline —
 * CD delivery and MDEC decode run normally — but MDEC DMA-out words are
 * served from the decoded Android movie frame for the current guest frame
 * instead of the disc stream's pixels. movie_subst_begin opens the movie
 * (and its WAV audio, when present); movie_subst_end closes it when the
 * CD playhead leaves the run. */
int  movie_subst_begin(const MovieSubstEntry* entry);
void movie_subst_end(void);
int  movie_subst_active(void);
int  movie_subst_active_range(uint32_t* start_lba, uint32_t* end_lba);
int  movie_subst_has_audio(void);
void movie_subst_on_mdec_frame(void);
uint32_t movie_subst_next_word(int depth, int bit15, int signed_);

/* Blocking playback of one MJPEG AVI (+ optional WAV audio) on the SDL
 * window. Must be called from a point where the guest is suspended (the
 * vblank callback). Any key/button skips. max_seconds <= 0 = play to end.
 * Returns 1 played to completion, 0 user-skipped, -1 stopped by
 * max_seconds (i.e. it was playing fine), -2 open/parse failure. */
int movie_player_play_file(const char* avi_path, const char* wav_path,
                           double max_seconds);

/* Decode-only self test: decodes up to max_frames video frames and parses
 * the WAV, printing a one-line summary. Returns frames decoded, or -1. */
int movie_player_decode_test(const char* avi_path, const char* wav_path,
                             int max_frames);

#ifdef __cplusplus
}
#endif

#endif /* PSX_MOVIE_PLAYER_H */
