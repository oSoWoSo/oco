if(NOT TARGET avif)
    get_filename_component(_avif_prefix "${CMAKE_CURRENT_LIST_DIR}/../../.." ABSOLUTE)
    add_library(avif STATIC IMPORTED)
    set_target_properties(avif PROPERTIES
        IMPORTED_LOCATION "${_avif_prefix}/lib/libavif-ladybird.a"
        INTERFACE_INCLUDE_DIRECTORIES "${_avif_prefix}/include/avif-ladybird"
        INTERFACE_LINK_LIBRARIES "dav1d;yuv;m")
    unset(_avif_prefix)
endif()
