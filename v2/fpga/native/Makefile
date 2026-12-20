CROSS_CC ?= aarch64-linux-gnu-gcc
CFLAGS   := -O2 -Wall -Wextra -Werror -std=c11 -pthread
LDFLAGS  := -pthread

.PHONY: all clean

all: libfpga_motion.so fpga_motion_cli

libfpga_motion.so: fpga_motion.c fpga_motion.h
	$(CROSS_CC) $(CFLAGS) -fPIC -shared -o $@ fpga_motion.c $(LDFLAGS)

fpga_motion_cli: fpga_motion_cli.c fpga_motion.c fpga_motion.h
	$(CROSS_CC) $(CFLAGS) -o $@ fpga_motion_cli.c fpga_motion.c $(LDFLAGS)

clean:
	rm -f libfpga_motion.so fpga_motion_cli
