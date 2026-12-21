library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;

entity blinker is
  port (
    clock_i : in  std_logic;
    led_o   : out std_logic
    );
end blinker;

architecture fast of blinker is

  signal counter : unsigned(22 downto 0);

begin

  -- No initial value: a module starts in an unknown state
  regs: process(clock_i)
  begin
    if rising_edge(clock_i) then
      counter <= counter + 1;
    end if;
  end process;

  led_o <= counter(counter'left);

end fast;
