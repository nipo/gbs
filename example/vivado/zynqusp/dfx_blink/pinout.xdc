create_clock -name cfgmclk -period 20.000 [get_pins startup/CFGMCLK]

set_property PACKAGE_PIN P9 [get_ports led_static]
set_property PACKAGE_PIN H2 [get_ports led_module]
set_property IOSTANDARD LVCMOS18 [get_ports {led_static led_module}]
