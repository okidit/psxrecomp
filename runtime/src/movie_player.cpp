/* movie_player.cpp — external movie playback for Android asset substitution
 * (F2) and the Extras gallery (F3).
 *
 * Two playback paths share the AVI/MJPEG + WAV decoding below:
 *  1. Substitution session: the guest keeps its authentic CD/MDEC timeline;
 *     movie_subst_begin() opens the Android movie for a manifest run and
 *     mdec.c serves DMA-out words from the decoded external frame matched
 *     to the guest's current MDEC frame (movie_subst_next_word). No guest
 *     pausing, no CD pacing tricks — phase transitions (fullscreen FMV ->
 *     window over the battlefield) happen on the game's own schedule.
 *  2. Standalone playback (movie_player_play_file): blocking playback used
 *     by the PSX_MOVIE_TEST hook now and the Extras menu (F3) later. It is
 *     invoked from the vblank callback, where the guest quantum is complete
 *     and no guest code runs until it returns (debug-pause seam). */

#include "movie_player.h"

#include <SDL3/SDL.h>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include <utility>
#include <vector>

/* psx_window_icon.cpp owns the global STB_IMAGE_IMPLEMENTATION but builds it
 * PNG-only (STBI_ONLY_PNG); movie frames are JPEG, so compile a private
 * static copy here (STATIC avoids duplicate symbols with the global one). */
#define STB_IMAGE_STATIC
#define STB_IMAGE_IMPLEMENTATION
#include "../third_party/stb_image.h"
#undef STB_IMAGE_IMPLEMENTATION

#include "gpu_gl_renderer.h"

/* psx_sdl_audio.h pulls psx_sdl.h (SDL2 compat shims) — declare the one
 * function we need locally instead of including it in this TU. */
extern "C" uint64_t psx_sdl_audio_capture_frames(void);

extern uint64_t s_frame_count; /* main.cpp guest vblank counter */

namespace {

std::string g_exe_dir;
std::vector<MovieSubstEntry> g_entries;
std::vector<MovieSubstEntry> g_ps1_entries; /* watch-only (execution logging) */
std::vector<char> g_ps1_logged;
MovieSubstEntry g_pending;
bool g_pending_valid = false;
int g_enabled = 0; /* resolved in movie_subst_init */

bool read_file(const char* path, std::vector<unsigned char>& out)
{
    FILE* f = std::fopen(path, "rb");
    if (!f) return false;
    std::fseek(f, 0, SEEK_END);
    long n = std::ftell(f);
    std::fseek(f, 0, SEEK_SET);
    if (n <= 0) { std::fclose(f); return false; }
    out.resize((size_t)n);
    bool ok = std::fread(out.data(), 1, (size_t)n, f) == (size_t)n;
    std::fclose(f);
    return ok;
}

uint32_t rd32le(const unsigned char* p) { return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24); }
uint16_t rd16le(const unsigned char* p) { return (uint16_t)(p[0] | (p[1] << 8)); }

struct AviMovie {
    std::vector<unsigned char> data;
    std::vector<std::pair<size_t, size_t>> chunks; /* (offset, size) of JPEG data */
    int width = 0, height = 0;
    double fps = 30.0;
};

void avi_walk(const unsigned char* d, AviMovie& m, size_t begin, size_t end,
              bool in_movi, int depth)
{
    size_t off = begin;
    while (off + 8 <= end) {
        const unsigned char* hdr = d + off;
        uint32_t sz = rd32le(hdr + 4);
        size_t body = off + 8;
        if (body + sz > end) sz = (uint32_t)(end - body);
        bool is_list = std::memcmp(hdr, "LIST", 4) == 0;
        if (is_list && sz >= 4) {
            char lt[5] = {0};
            std::memcpy(lt, d + body, 4);
            if (depth < 3)
                avi_walk(d, m, body + 4, body + sz,
                         in_movi || std::strcmp(lt, "movi") == 0, depth + 1);
        } else if (in_movi) {
            if (std::memcmp(hdr + 2, "dc", 2) == 0 || std::memcmp(hdr + 2, "db", 2) == 0)
                m.chunks.emplace_back(body, sz);
        } else if (std::memcmp(hdr, "avih", 4) == 0 && sz >= 4) {
            uint32_t usec = rd32le(d + body);
            if (usec > 0) m.fps = 1000000.0 / (double)usec;
        } else if (std::memcmp(hdr, "strh", 4) == 0 && sz >= 56) {
            uint32_t scale = rd32le(d + body + 20);
            uint32_t rate = rd32le(d + body + 24);
            if (scale && rate) m.fps = (double)rate / (double)scale;
            uint16_t r = rd16le(d + body + 52), b = rd16le(d + body + 54);
            uint16_t l = rd16le(d + body + 48), t = rd16le(d + body + 50);
            if (r > l && b > t) { m.width = r - l; m.height = b - t; }
        } else if (std::memcmp(hdr, "strf", 4) == 0 && sz >= 12) {
            int32_t w = (int32_t)rd32le(d + body + 4);
            int32_t h = (int32_t)rd32le(d + body + 8);
            if (w > 0 && h != 0) { m.width = w; m.height = h < 0 ? -h : h; }
        }
        off = body + sz + (sz & 1u);
    }
}

bool avi_load(const char* path, AviMovie& m)
{
    if (!read_file(path, m.data) || m.data.size() < 12) return false;
    const unsigned char* d = m.data.data();
    if (std::memcmp(d, "RIFF", 4) != 0 || std::memcmp(d + 8, "AVI ", 4) != 0) return false;
    avi_walk(d, m, 12, m.data.size(), false, 0);
    return !m.chunks.empty();
}

/* Decode frame i as RGB24 (no swizzle). */
bool avi_decode_frame_rgb(const AviMovie& m, size_t i,
                          std::vector<unsigned char>& rgb, int& w, int& h)
{
    if (i >= m.chunks.size()) return false;
    int x = 0, y = 0, comp = 0;
    unsigned char* px = stbi_load_from_memory(m.data.data() + m.chunks[i].first,
                                              (int)m.chunks[i].second, &x, &y, &comp, 3);
    if (!px) return false;
    rgb.assign(px, px + (size_t)x * y * 3);
    stbi_image_free(px);
    w = x; h = y;
    return true;
}

/* Nearest-neighbour contain-fit of an RGB24 frame into a tw x th RGB24
 * buffer (black bars). Used for substitution frames (target = STR size). */
void scale_contain_rgb(const std::vector<unsigned char>& px, int w, int h,
                       int tw, int th, std::vector<unsigned char>& out)
{
    out.assign((size_t)tw * th * 3, 0);
    if (w <= 0 || h <= 0 || tw <= 0 || th <= 0 || px.size() < (size_t)w * h * 3) return;
    float scale = std::min((float)tw / w, (float)th / h);
    int dw = (int)(w * scale), dh = (int)(h * scale);
    if (dw < 1) dw = 1;
    if (dh < 1) dh = 1;
    int ox = (tw - dw) / 2, oy = (th - dh) / 2;
    for (int y = 0; y < dh; y++) {
        int sy = (int)((y + 0.5f) / scale);
        if (sy >= h) sy = h - 1;
        const unsigned char* srow = &px[(size_t)sy * w * 3];
        unsigned char* drow = &out[((size_t)(oy + y) * tw + ox) * 3];
        for (int x = 0; x < dw; x++) {
            int sx = (int)((x + 0.5f) / scale);
            if (sx >= w) sx = w - 1;
            std::memcpy(drow + (size_t)x * 3, srow + (size_t)sx * 3, 3);
        }
    }
}

struct WavInfo {
    int channels = 0, rate = 0;
    size_t data_off = 0, data_size = 0;
};

bool wav_parse(const char* path, WavInfo& w, std::vector<unsigned char>& bytes)
{
    if (!read_file(path, bytes) || bytes.size() < 44) return false;
    const unsigned char* d = bytes.data();
    if (std::memcmp(d, "RIFF", 4) != 0 || std::memcmp(d + 8, "WAVE", 4) != 0) return false;
    size_t off = 12;
    while (off + 8 <= bytes.size()) {
        uint32_t sz = rd32le(d + off + 4);
        if (std::memcmp(d + off, "fmt ", 4) == 0 && sz >= 16) {
            w.channels = rd16le(d + off + 10);
            w.rate = (int)rd32le(d + off + 12);
        } else if (std::memcmp(d + off, "data", 4) == 0) {
            w.data_off = off + 8;
            w.data_size = sz;
            break;
        }
        off += 8 + sz + (sz & 1u);
    }
    return w.channels > 0 && w.rate > 0 && w.data_size > 0;
}

/* Open a WAV file and start queued playback on the default device.
 * Returns the stream (caller destroys) or nullptr. */
SDL_AudioStream* start_wav_audio(const char* wav_path)
{
    if (!wav_path) return nullptr;
    WavInfo wi;
    std::vector<unsigned char> bytes;
    if (!wav_parse(wav_path, wi, bytes)) return nullptr;
    SDL_AudioSpec spec{};
    spec.format = SDL_AUDIO_S16LE;
    spec.channels = wi.channels;
    spec.freq = wi.rate;
    SDL_AudioStream* stream = SDL_OpenAudioDeviceStream(
        SDL_AUDIO_DEVICE_DEFAULT_PLAYBACK, &spec, nullptr, nullptr);
    if (!stream) return nullptr;
    size_t avail = wi.data_size;
    if (wi.data_off + avail > bytes.size()) avail = bytes.size() - wi.data_off;
    SDL_PutAudioStreamData(stream, bytes.data() + wi.data_off, (int)avail);
    SDL_ResumeAudioStreamDevice(stream);
    return stream;
}

constexpr int kCanvasW = 480, kCanvasH = 272;

/* Contain-fit an RGB24 frame into the 480x272 BGRA canvas the GL present
 * path expects (GL_BGRA/UNSIGNED_BYTE upload). */
void compose_canvas_bgra(const std::vector<unsigned char>& rgb, int w, int h,
                         std::vector<unsigned char>& canvas)
{
    canvas.assign((size_t)kCanvasW * kCanvasH * 4, 0);
    for (size_t i = 3; i < canvas.size(); i += 4) canvas[i] = 255;
    if (w <= 0 || h <= 0 || rgb.size() < (size_t)w * h * 3) return;
    float scale = std::min((float)kCanvasW / w, (float)kCanvasH / h);
    int dw = (int)(w * scale), dh = (int)(h * scale);
    if (dw < 1) dw = 1;
    if (dh < 1) dh = 1;
    int ox = (kCanvasW - dw) / 2, oy = (kCanvasH - dh) / 2;
    for (int y = 0; y < dh; y++) {
        int sy = (int)((y + 0.5f) / scale);
        if (sy >= h) sy = h - 1;
        const unsigned char* srow = &rgb[(size_t)sy * w * 3];
        unsigned char* drow = &canvas[((size_t)(oy + y) * kCanvasW + ox) * 4];
        for (int x = 0; x < dw; x++) {
            int sx = (int)((x + 0.5f) / scale);
            if (sx >= w) sx = w - 1;
            const unsigned char* s = srow + (size_t)sx * 3;
            unsigned char* dpx = drow + (size_t)x * 4;
            dpx[0] = s[2]; dpx[1] = s[1]; dpx[2] = s[0]; dpx[3] = 255;
        }
    }
}

/* ---- substitution session state ---- */
struct Session {
    bool active = false;
    AviMovie movie;
    int str_w = 0, str_h = 0;
    uint32_t start_lba = 0, end_lba = 0;
    long guest_frames = 0;
    long cur_ext = -1;
    std::vector<unsigned char> frame_rgb; /* scaled to str_w x str_h, RGB24 */
    std::vector<unsigned char> served_log; /* mid-movie frame's DMA words (debug) */
    std::vector<unsigned char> diag_rgb;   /* same frame, decoded RGB24 */
    bool served_overflow = false;
    bool diag_logged = false;
    bool diag_capturing = false;
    bool diag_done = false;
    size_t byte_cursor = 0;
    SDL_AudioStream* audio = nullptr;
    char file[128] = {0};
};
Session g_ses;

int pack555_chan(int c)
{
    int v = (c + 4) >> 3;
    return v > 0x1F ? 0x1F : v;
}

} // namespace

extern "C" {

int movie_subst_init(const char* exe_dir)
{
    g_exe_dir = exe_dir ? exe_dir : "";
    g_entries.clear();
    g_enabled = 0;
    const char* env = std::getenv("PSX_ANDROID_ASSETS");
    const bool android_disabled = (env && env[0] == '0');
    if (android_disabled)
        std::fprintf(stdout, "psxrecomp: android movie substitution disabled (PSX_ANDROID_ASSETS=0)\n");
    std::string path = g_exe_dir + "/android_assets/manifest.txt";
    FILE* f = android_disabled ? nullptr : std::fopen(path.c_str(), "r");
    if (!f) {
        /* No Android manifest (or disabled): still load the PS1 watchlist
         * below so recording-session run-start logging works. */
        g_ps1_entries.clear();
        std::string ppath = g_exe_dir + "/ps1_assets/manifest.txt";
        FILE* pf = std::fopen(ppath.c_str(), "r");
        if (pf) {
            char pLine[512];
            while (std::fgets(pLine, sizeof(pLine), pf)) {
                if (pLine[0] == '#' || pLine[0] == '\n' || pLine[0] == '\0') continue;
                int disc = 0;
                unsigned start = 0, end = 0;
                char file[128] = {0};
                if (std::sscanf(pLine, "%d\t%u\t%u\t%127s", &disc, &start, &end, file) != 4)
                    continue;
                MovieSubstEntry e{};
                e.disc = disc; e.start_lba = start; e.end_lba = end;
                std::snprintf(e.file, sizeof(e.file), "%s", file);
                g_ps1_entries.push_back(e);
            }
            std::fclose(pf);
            g_ps1_logged.assign(g_ps1_entries.size(), 0);
        }
        return 0;
    }
    char line[512];
    while (std::fgets(line, sizeof(line), f)) {
        if (line[0] == '#' || line[0] == '\n' || line[0] == '\0') continue;
        int disc = 0;
        unsigned start = 0, end = 0;
        char file[128] = {0};
        if (std::sscanf(line, "%d\t%u\t%u\t%127s", &disc, &start, &end, file) != 4)
            continue;
        if (disc <= 0) continue; /* extras have no disc trigger */
        MovieSubstEntry e{};
        e.disc = disc; e.start_lba = start; e.end_lba = end;
        std::snprintf(e.file, sizeof(e.file), "%s", file);
        g_entries.push_back(e);
    }
    std::fclose(f);
    if (!g_entries.empty()) g_enabled = 1;

    /* PS1 watchlist (ps1_assets/manifest.txt): execution-context logging
     * for audio recording sessions — first read per run prints the guest
     * frame and captured-audio frame count at trigger time. */
    g_ps1_entries.clear();
    {
        std::string ppath = g_exe_dir + "/ps1_assets/manifest.txt";
        FILE* pf = std::fopen(ppath.c_str(), "r");
        if (pf) {
            char pLine[512];
            while (std::fgets(pLine, sizeof(pLine), pf)) {
                if (pLine[0] == '#' || pLine[0] == '\n' || pLine[0] == '\0') continue;
                int disc = 0;
                unsigned start = 0, end = 0;
                char file[128] = {0};
                if (std::sscanf(pLine, "%d\t%u\t%u\t%127s", &disc, &start, &end, file) != 4)
                    continue;
                MovieSubstEntry e{};
                e.disc = disc; e.start_lba = start; e.end_lba = end;
                std::snprintf(e.file, sizeof(e.file), "%s", file);
                g_ps1_entries.push_back(e);
            }
            std::fclose(pf);
            g_ps1_logged.assign(g_ps1_entries.size(), 0);
        }
    }
    return (int)g_entries.size();
}

const char* movie_subst_exe_dir(void) { return g_exe_dir.c_str(); }
int movie_subst_enabled(void) { return g_enabled; }
int movie_subst_entry_count(void) { return (int)g_entries.size(); }

int movie_subst_note_read(int disc_index0, uint32_t lba, int mode_reg, int xa_active,
                          int str_w, int str_h)
{
    static int s_prev_lba = -1;
    static int s_inside = -1;   /* index into g_entries, -1 = outside all runs */
    static int s_logged = -1;   /* last entry index diagnostic-logged */
    const int prev = s_prev_lba;
    s_prev_lba = (int)lba;
    /* PS1 run-start execution log (recording sessions): once per run.
     * LBA-only match (disc index can be wrong in fresh profiles; the log
     * line carries the manifest disc, which is what matters here). */
    for (size_t i = 0; i < g_ps1_entries.size(); i++) {
        const auto& pe = g_ps1_entries[i];
        if (!g_ps1_logged[i] && lba == pe.start_lba) {
            g_ps1_logged[i] = 1;
            std::fprintf(stdout,
                         "psxrecomp: ps1 movie run start: %s disc%d LBA %u guest_frame=%llu audio_frames=%llu\n",
                         pe.file, pe.disc, lba,
                         (unsigned long long)s_frame_count,
                         (unsigned long long)psx_sdl_audio_capture_frames());
            std::fflush(stdout);
        }
    }
    if (!g_enabled || g_pending_valid || g_ses.active)
        return 0;
    int hit = -1;
    for (size_t i = 0; i < g_entries.size(); i++) {
        const auto& e = g_entries[i];
        if (e.disc == disc_index0 + 1 && lba >= e.start_lba && lba <= e.end_lba) {
            hit = (int)i;
            break;
        }
    }
    if (hit < 0) {
        s_inside = -1;
        return 0;
    }
    const MovieSubstEntry& e = g_entries[(size_t)hit];
    const bool at_start = (lba == e.start_lba);
    const bool sequential_entry =
        (prev == (int)lba - 1) && (lba > e.start_lba) &&
        (lba - e.start_lba <= 150) && (s_inside != hit);
    if (s_inside != hit && s_logged != hit) {
        s_logged = hit;
        std::fprintf(stdout,
                     "psxrecomp: android movie range hit: %s disc%d LBA %u..%u, "
                     "first read LBA %u mode=0x%02x xa=%d\n",
                     e.file, e.disc, e.start_lba, e.end_lba, lba, mode_reg, xa_active);
        std::fflush(stdout);
    }
    s_inside = hit;
    if (at_start || sequential_entry) {
        g_pending = e;
        if (str_w > 0 && str_h > 0) {
            g_pending.str_w = str_w;
            g_pending.str_h = str_h;
        }
        g_pending_valid = true;
        std::fprintf(stdout,
                     "psxrecomp: android movie trigger: %s at LBA %u (mode=0x%02x xa=%d)\n",
                     e.file, lba, mode_reg, xa_active);
        std::fflush(stdout);
        return 1;
    }
    return 0;
}

int movie_subst_take_pending(MovieSubstEntry* out)
{
    if (!g_pending_valid || !out) return 0;
    *out = g_pending;
    g_pending_valid = false;
    return 1;
}

int movie_subst_begin(const MovieSubstEntry* entry)
{
    if (!entry) return 0;
    movie_subst_end();
    std::string path = g_exe_dir + "/android_assets/movies/" + entry->file;
    AviMovie m;
    if (!avi_load(path.c_str(), m)) {
        std::fprintf(stderr, "psxrecomp: android movie: cannot open %s\n", path.c_str());
        return 0;
    }
    g_ses.movie = std::move(m);
    g_ses.str_w = entry->str_w > 0 ? entry->str_w : g_ses.movie.width;
    g_ses.str_h = entry->str_h > 0 ? entry->str_h : g_ses.movie.height;
    g_ses.start_lba = entry->start_lba;
    g_ses.end_lba = entry->end_lba;
    g_ses.guest_frames = 0;
    g_ses.cur_ext = -1;
    g_ses.byte_cursor = 0;
    g_ses.frame_rgb.clear();
    g_ses.served_log.clear();
    g_ses.diag_rgb.clear();
    g_ses.served_overflow = false;
    g_ses.diag_logged = false;
    g_ses.diag_capturing = false;
    g_ses.diag_done = false;
    std::snprintf(g_ses.file, sizeof(g_ses.file), "%s", entry->file);

    std::string wav = path;
    const std::string suf = ".mjpeg.avi";
    if (wav.size() >= suf.size() &&
        wav.compare(wav.size() - suf.size(), suf.size(), suf) == 0)
        wav.replace(wav.size() - suf.size(), suf.size(), ".wav");
    g_ses.audio = start_wav_audio(wav.c_str());

    g_ses.active = true;
    std::fprintf(stdout,
                 "psxrecomp: android movie begin: %s (str %dx%d, source %.2f fps, %zu frames, audio=%s)\n",
                 entry->file, g_ses.str_w, g_ses.str_h, g_ses.movie.fps,
                 g_ses.movie.chunks.size(), g_ses.audio ? "yes" : "no");
    std::fflush(stdout);
    return 1;
}

/* Minimal 24bpp BMP writer for the first-frame diagnostics below. */
void write_bmp24(const char* path, const unsigned char* rgb, int w, int h, bool served15)
{
    if (!rgb || w <= 0 || h <= 0) return;
    FILE* f = std::fopen(path, "wb");
    if (!f) return;
    const int row = (w * 3 + 3) & ~3;
    const int img_size = row * h;
    const int hdr = 54;
    unsigned char hh[54] = {0};
    hh[0] = 'B'; hh[1] = 'M';
    uint32_t total = hdr + img_size;
    std::memcpy(hh + 2, &total, 4);
    std::memcpy(hh + 10, &hdr, 4);
    uint32_t dib = 40;
    std::memcpy(hh + 14, &dib, 4);
    std::memcpy(hh + 18, &w, 4);
    std::memcpy(hh + 22, &h, 4);
    uint16_t planes = 1, bpp = 24;
    std::memcpy(hh + 26, &planes, 2);
    std::memcpy(hh + 28, &bpp, 2);
    std::memcpy(hh + 34, &img_size, 4);
    std::fwrite(hh, 1, 54, f);
    std::vector<unsigned char> pxrow(row);
    for (int y = h - 1; y >= 0; y--) {
        for (int x = 0; x < w; x++) {
            unsigned char r = 0, g = 0, b = 0;
            if (served15) {
                /* served words are macroblock-ordered column-major and
                 * packed R in low bits (emit_rgb_pixel layout). */
                const int by_count = h / 16;
                size_t spx;
                if (by_count > 0) {
                    int bx = x / 16, by = y / 16;
                    size_t blk = (size_t)bx * by_count + by;
                    spx = blk * 256 + (size_t)(y % 16) * 16 + (x % 16);
                } else {
                    spx = (size_t)y * w + x;
                }
                const unsigned char* p = rgb + spx * 2;
                uint16_t v = (uint16_t)(p[0] | (p[1] << 8));
                r = (unsigned char)(((v >> 0) & 31) << 3);
                g = (unsigned char)(((v >> 5) & 31) << 3);
                b = (unsigned char)(((v >> 10) & 31) << 3);
            } else {
                const unsigned char* p = rgb + ((size_t)y * w + x) * 3;
                r = p[0]; g = p[1]; b = p[2];
            }
            pxrow[x * 3 + 0] = b; pxrow[x * 3 + 1] = g; pxrow[x * 3 + 2] = r;
        }
        std::fwrite(pxrow.data(), 1, row, f);
    }
    std::fclose(f);
}

void movie_subst_end(void)
{
    if (!g_ses.active) return;
    std::fprintf(stdout, "psxrecomp: android movie end: %s (guest frames %ld)\n",
                 g_ses.file, g_ses.guest_frames);
    if (!g_ses.served_log.empty() && g_ses.str_w > 0 && g_ses.str_h > 0) {
        const std::string base = g_exe_dir + "/android_movie_diag_";
        write_bmp24((base + "served15.bmp").c_str(), g_ses.served_log.data(),
                    g_ses.str_w, g_ses.str_h, true);
        const unsigned char* rgbp = !g_ses.diag_rgb.empty() ? g_ses.diag_rgb.data()
                                  : (!g_ses.frame_rgb.empty() ? g_ses.frame_rgb.data() : nullptr);
        if (rgbp)
            write_bmp24((base + "frame_rgb.bmp").c_str(), rgbp,
                        g_ses.str_w, g_ses.str_h, false);
        std::fprintf(stdout,
                     "psxrecomp: android movie diag: served_log=%zu bytes overflow=%d\n",
                     g_ses.served_log.size(), g_ses.served_overflow ? 1 : 0);
    }
    std::fflush(stdout);
    if (g_ses.audio) {
        SDL_DestroyAudioStream(g_ses.audio);
        g_ses.audio = nullptr;
    }
    g_ses.movie = AviMovie{};
    g_ses.frame_rgb.clear();
    g_ses.active = false;
    g_ses.cur_ext = -1;
    g_ses.byte_cursor = 0;
}

int movie_subst_active(void) { return g_ses.active ? 1 : 0; }

int movie_subst_active_range(uint32_t* start_lba, uint32_t* end_lba)
{
    if (!g_ses.active) return 0;
    if (start_lba) *start_lba = g_ses.start_lba;
    if (end_lba) *end_lba = g_ses.end_lba;
    return 1;
}

int movie_subst_has_audio(void) { return (g_ses.active && g_ses.audio) ? 1 : 0; }

void movie_subst_on_mdec_frame(void)
{
    if (!g_ses.active || g_ses.movie.chunks.empty()) return;
    /* Guest STR frames run at 15 fps (jPSXdec's STR cadence; Android encodes
     * carry the same frames duplicated at ~30 fps). */
    long want = (long)(g_ses.guest_frames * (g_ses.movie.fps / 15.0));
    g_ses.guest_frames++;
    long last = (long)g_ses.movie.chunks.size() - 1;
    if (want > last) want = last;
    if (want < 0) want = 0;
    if (g_ses.diag_capturing) {
        g_ses.diag_capturing = false;
        g_ses.diag_done = true;
    }
    if (want == g_ses.cur_ext) return;
    std::vector<unsigned char> rgb;
    int w = 0, h = 0;
    if (avi_decode_frame_rgb(g_ses.movie, (size_t)want, rgb, w, h) &&
        g_ses.str_w > 0 && g_ses.str_h > 0) {
        scale_contain_rgb(rgb, w, h, g_ses.str_w, g_ses.str_h, g_ses.frame_rgb);
        g_ses.cur_ext = want;
        if (g_ses.guest_frames == 101 && !g_ses.diag_done) {
            g_ses.diag_rgb = g_ses.frame_rgb;
            g_ses.served_log.clear();
            g_ses.diag_capturing = true;
        }
    }
    g_ses.byte_cursor = 0;
}

uint32_t movie_subst_next_word(int depth, int bit15, int signed_)
{
    if (!g_ses.active || g_ses.frame_rgb.empty()) return 0;
    const unsigned char* px = g_ses.frame_rgb.data();
    size_t total = g_ses.frame_rgb.size();
    size_t cur = g_ses.byte_cursor;
    g_ses.byte_cursor += 4;
    if (!g_ses.diag_logged) {
        g_ses.diag_logged = true;
        std::fprintf(stdout,
                     "psxrecomp: android movie first frame: depth=%d bit15=%d signed=%d str=%dx%d\n",
                     depth, bit15, signed_, g_ses.str_w, g_ses.str_h);
        std::fflush(stdout);
    }
    /* The MDEC DMA-out stream is macroblock-ordered column-major (16x16
     * blocks, stream block b -> column b/blocks_y, row b%blocks_y), NOT
     * frame raster order — verified against authentic captured words
     * (MSE ~1 column-major vs ~1500 linear). Map stream pixel -> frame
     * pixel through that order. */
    auto stream_px_to_frame = [&](size_t spx) -> size_t {
        const int tw = g_ses.str_w, th = g_ses.str_h;
        if (tw <= 0 || th <= 0) return spx;
        const int by_count = th / 16;
        if (by_count <= 0) return spx;
        size_t blk = spx / 256;
        size_t within = spx % 256;
        int bx = (int)(blk / (size_t)by_count);
        int by = (int)(blk % (size_t)by_count);
        int fx = bx * 16 + (int)(within % 16);
        int fy = by * 16 + (int)(within / 16);
        if (fx >= tw || fy >= th) return (size_t)-1;
        return (size_t)fy * (size_t)tw + (size_t)fx;
    };
    uint32_t w = 0;
    if (depth == 3) {
        /* 16bpp: one word = two RGB555 pixels (+ optional xor mask). */
        size_t base_px = cur / 2;
        for (int k = 0; k < 2; k++) {
            size_t pi = stream_px_to_frame(base_px + (size_t)k);
            uint32_t pk = 0;
            if (pi != (size_t)-1 && pi * 3 + 2 < total) {
                const unsigned char* p = px + pi * 3;
                pk = (uint32_t)(pack555_chan(p[0]) | (pack555_chan(p[1]) << 5) |
                                (pack555_chan(p[2]) << 10));
                pk ^= (uint32_t)((bit15 ? 0x8000u : 0u) | (signed_ ? 0x4210u : 0u));
            }
            w |= pk << (16 * k);
        }
    } else {
        /* 24bpp: byte stream R,G,B[,R...] with optional signed xor. */
        uint8_t xr = signed_ ? 0x80u : 0u;
        for (int k = 0; k < 4; k++) {
            size_t bi = cur + (size_t)k;
            size_t pi = stream_px_to_frame(bi / 3);
            uint32_t b = (pi != (size_t)-1 && pi * 3 + (bi % 3) < total)
                             ? (uint32_t)(px[pi * 3 + (bi % 3)] ^ xr)
                             : 0u;
            w |= b << (8 * k);
        }
    }
    if (g_ses.diag_capturing) {
        const size_t cap = (size_t)g_ses.str_w * g_ses.str_h * 2 + 256;
        if (g_ses.served_log.size() + 4 <= cap) {
            for (int k = 0; k < 4; k++)
                g_ses.served_log.push_back((unsigned char)((w >> (8 * k)) & 0xFF));
        } else {
            g_ses.served_overflow = true;
        }
    }
    return w;
}

int movie_player_decode_test(const char* avi_path, const char* wav_path, int max_frames)
{
    AviMovie m;
    if (!avi_load(avi_path, m)) {
        std::fprintf(stderr, "movie_test: cannot open/parse AVI %s\n", avi_path ? avi_path : "(null)");
        return -1;
    }
    int want = max_frames > 0 ? max_frames : 30;
    int done = 0;
    std::vector<unsigned char> frame;
    int w = 0, h = 0;
    size_t n = m.chunks.size() < (size_t)want ? m.chunks.size() : (size_t)want;
    for (size_t i = 0; i < n; i++)
        if (avi_decode_frame_rgb(m, i, frame, w, h)) done++;
    WavInfo wi;
    std::vector<unsigned char> wbytes;
    bool have_wav = wav_path && wav_parse(wav_path, wi, wbytes);
    std::fprintf(stderr,
                 "movie_test: %s %dx%d fps=%.2f frames=%zu decoded=%d wav=%s%s\n",
                 avi_path, m.width, m.height, m.fps, m.chunks.size(), done,
                 have_wav ? "yes" : "no",
                 have_wav ? (" " + std::to_string(wi.rate) + "Hz ch" + std::to_string(wi.channels)).c_str() : "");
    return done;
}

int movie_player_play_file(const char* avi_path, const char* wav_path, double max_seconds)
{
    AviMovie m;
    if (!avi_path || !avi_load(avi_path, m)) {
        std::fprintf(stderr, "psxrecomp: movie: cannot open %s\n", avi_path ? avi_path : "(null)");
        return -2;
    }

    SDL_AudioStream* astream = start_wav_audio(wav_path);

    std::vector<unsigned char> frame, canvas;
    canvas.reserve((size_t)kCanvasW * kCanvasH * 4);
    const Uint64 t0 = SDL_GetTicksNS();
    long cur = -1;
    int result = 1; /* 1 finished, 0 skipped */
    bool quit = false;
    for (;;) {
        SDL_Event ev;
        while (SDL_PollEvent(&ev)) {
            if (ev.type == SDL_EVENT_QUIT) {
                SDL_PushEvent(&ev);
                quit = true; result = 0;
            } else if (ev.type == SDL_EVENT_KEY_DOWN ||
                       ev.type == SDL_EVENT_GAMEPAD_BUTTON_DOWN ||
                       ev.type == SDL_EVENT_MOUSE_BUTTON_DOWN) {
                result = 0; quit = true;
            }
        }
        if (quit) break;
        double elapsed = (double)(SDL_GetTicksNS() - t0) / 1e9;
        if (max_seconds > 0 && elapsed > max_seconds) { result = -1; break; }
        long due = (long)(elapsed * m.fps);
        if (due >= (long)m.chunks.size()) break;
        if (due != cur) {
            if (due - cur > 3) cur = due - 1; /* drop frames when behind */
            int w = 0, h = 0;
            if (avi_decode_frame_rgb(m, (size_t)(cur + 1), frame, w, h)) {
                /* compose_canvas_bgra takes RGB24 from avi_decode_frame_rgb */
                std::vector<unsigned char> picked;
                scale_contain_rgb(frame, w, h, kCanvasW, kCanvasH, picked);
                canvas.assign((size_t)kCanvasW * kCanvasH * 4, 0);
                for (size_t i = 0; i + 2 < picked.size() && i / 4 * 4 + 3 < canvas.size(); i += 3) {
                    size_t px = i / 3;
                    unsigned char* dpx = &canvas[px * 4];
                    dpx[0] = picked[i + 2]; dpx[1] = picked[i + 1]; dpx[2] = picked[i];
                    dpx[3] = 255;
                }
                gl_renderer_present((const uint32_t*)canvas.data(), kCanvasW, kCanvasH,
                                    1, 0, 0);
            }
            cur++;
        }
        SDL_Delay(1);
    }
    if (astream) SDL_DestroyAudioStream(astream);
    return result;
}

} // extern "C"
