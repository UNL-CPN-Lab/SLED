# Built inside the FlexRIC tree as examples/xApp/c/slice_dyn (see Dockerfile.xapp):
# the source is copied there and "add_subdirectory(slice_dyn)" appended to
# examples/xApp/c/CMakeLists.txt, so it links exactly like the stock xApps.
add_executable(slice_dyn_xapp
               slice_dyn_xapp.c
               ../../../../src/util/alg_ds/alg/defer.c
               ../../../../src/util/time_now_us.c
               )

target_link_libraries(slice_dyn_xapp
                      PUBLIC
                      e42_xapp
                      -pthread
                      -lsctp
                      -ldl
                      )
