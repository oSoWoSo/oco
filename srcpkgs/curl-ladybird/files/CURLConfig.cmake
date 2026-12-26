# Export the target FindCURL expects without importing stock libcurl's pkg-config data.
if(NOT TARGET CURL::libcurl)
    get_filename_component(_curl_ladybird_prefix "${CMAKE_CURRENT_LIST_DIR}/../../.." ABSOLUTE)
    add_library(CURL::libcurl SHARED IMPORTED)
    set_target_properties(CURL::libcurl PROPERTIES
        IMPORTED_LOCATION "${_curl_ladybird_prefix}/lib/libcurl-ladybird.so"
        INTERFACE_INCLUDE_DIRECTORIES "${_curl_ladybird_prefix}/include/curl-ladybird")
    unset(_curl_ladybird_prefix)
endif()
