library ieee;
use ieee.std_logic_1164.all;

package slot is

  component blinker is
    port (
      clock_i : in  std_logic;
      led_o   : out std_logic
      );
  end component;

end package;
