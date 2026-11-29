#include <algorithm>
#include <array>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <fstream>
#include <vector>

constexpr unsigned width = 5120, height = 2880, tileWidth = 32, tileHeight = 16;

static std::vector<uint32_t> load(const char* path) {
    std::ifstream file(path, std::ios::binary);
    std::vector<uint32_t> pixels(width * height);
    if (!file.read(reinterpret_cast<char*>(pixels.data()), pixels.size() * sizeof(uint32_t)) ||
        file.peek() != std::ifstream::traits_type::eof()) {
        std::fprintf(stderr, "Invalid native 5K texture image: %s\n", path);
        std::exit(1);
    }
    return pixels;
}

int main(int argc, char** argv) {
    if (argc != 5) return 2;
    auto reference = load(argv[1]);
    std::array<bool, (width / tileWidth) * (height / tileHeight)> changed{};
    std::printf("{\"pairs\":[");
    for (int pair = 1; pair <= 3; ++pair) {
        auto future = load(argv[pair + 1]);
        size_t different = 0, moreThanOne = 0;
        unsigned maxDelta = 0;
        std::array<bool, changed.size()> pairTiles{};
        for (unsigned y = 0; y < height; ++y) {
            for (unsigned x = 0; x < width; ++x) {
                const size_t offset = y * width + x;
                if (reference[offset] != future[offset]) {
                    ++different;
                    unsigned delta = 0;
                    for (unsigned shift = 0; shift < 32; shift += 8) {
                        const auto before = int((reference[offset] >> shift) & 255u);
                        const auto after = int((future[offset] >> shift) & 255u);
                        delta = std::max(delta, unsigned(std::abs(before - after)));
                    }
                    maxDelta = std::max(maxDelta, delta);
                    moreThanOne += delta > 1;
                    pairTiles[(y / tileHeight) * (width / tileWidth) + (x / tileWidth)] = true;
                }
            }
        }
        size_t perPair = 0;
        for (size_t t = 0; t < changed.size(); ++t) {
            changed[t] |= pairTiles[t];
            perPair += pairTiles[t];
        }
        std::printf("%s{\"pixels\":%zu,\"tiles\":%zu,\"max_channel_delta\":%u,\"pixels_above_one_step\":%zu}",
                    pair == 1 ? "" : ",", different, perPair, maxDelta, moreThanOne);
        reference.swap(future);
    }
    size_t stable = 0;
    for (bool value : changed) stable += !value;
    std::printf("],\"tile_size\":[%u,%u],\"stable_tiles_in_all_four_frames\":%zu,\"tiles\":%zu}\n", tileWidth, tileHeight,
                stable, changed.size());
}
