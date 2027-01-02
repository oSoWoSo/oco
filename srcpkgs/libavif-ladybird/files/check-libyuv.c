#include <avif/avif.h>
#include <stdio.h>

int main(void)
{
    unsigned int version = avifLibYUVVersion();
    printf("libavif YUV conversion: libyuv %u\n", version);
    return version == 0;
}
