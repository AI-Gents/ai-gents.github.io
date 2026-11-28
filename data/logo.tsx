import { Avatar, Text, HStack } from "@chakra-ui/react";

export const Logo = () => {
  return (
    <HStack>
      <Avatar size="sm" src="/axcalon-icon.png" />
      <Text fontSize="3xl" fontWeight="bold">
        AXCALON
      </Text>
    </HStack>
  );
};
